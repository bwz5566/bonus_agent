"""Persistent external Agent. The MCP server remains the authority on case state."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import time

from bonus_agent.agent_transport import MCPTransport, TransportError
from bonus_agent.infra.atomic import read_state_text, write_text

ACTIVE = {"RUNNING", "AWAITING_AGENT"}
HUMAN = {"NEEDS_CONFIRMATION", "AWAITING_TOTAL_CONFIRMATION"}


class Pause(RuntimeError):
    """Do not reissue a paid call or override a business decision."""


def digest(value):
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


def event(**fields):
    print(json.dumps(dict(time=time.strftime("%Y-%m-%d %H:%M:%S"), **fields), ensure_ascii=False), flush=True)


class _StatusChanged(Exception):
    """A fresh authenticated status supersedes an obsolete run or node."""

    def __init__(self, status):
        self.status = status


class BudgetPause(Pause):
    pass


class DuplicatePause(Pause):
    pass


class SourceRecheck(Pause):
    """A previously observed page cannot be verified after reconnecting."""


class Journal:
    """One writer per endpoint/case. Never journal tokens, source packets or model prompts."""

    def __init__(self, root, cid, limit):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", cid) or limit <= 0:
            raise Pause("案卷编号或编制额度无效。")
        self.cid = cid
        self.limit = limit
        self.root = Path(root)
        self.file = self.root / (cid + ".json")
        self.available = None
        self.server_used = None
        self.server_unconfirmed = 0
        self.link = None

    def __enter__(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.lock = self.file.with_suffix(".lock").open("a+b")
        try:
            self.lock.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.lock.close()
            raise Pause("已有 Agent 正在处理此案，或本地锁不可用。") from None
        try:
            try:
                self.data = self.read()
            except FileNotFoundError:
                self.data = dict(used=0, reserved=0, submitted=0)
        except BaseException:
            self.lock.close()
            raise
        return self

    def read(self):
        try:
            data = json.loads(read_state_text(self.file))
            if not isinstance(data, dict) or any(
                type(data.get(k)) is not int or data[k] < 0 for k in ("used", "reserved", "submitted")
            ):
                raise ValueError
            return data
        except FileNotFoundError:
            raise
        except (OSError, ValueError, RecursionError):
            raise Pause("编制账本无法读取，请保留原记录并核实历史用量。") from None

    def __exit__(self, *_):
        self.lock.close()

    def save(self, **fields):
        data = dict(self.data, **fields)
        # Reuse the service's durable writer. Only replacement of the already
        # flushed file may retry, never a reservation, a provider call or an ACK.
        try:
            write_text(self.file, json.dumps(data, ensure_ascii=False, allow_nan=False))
        except OSError as exc:
            raise Pause("编制账本未能保存，已暂停。请检查文件占用、写入权限和磁盘空间。"
                        "保留原账本，先核对本次用量和预留，再继续核算。") from exc
        self.data = data

    def observe_budget(self, budget):
        # The server has already deducted its own pending reservations.
        # An explicit unlimited limit supersedes a previously finite limit.
        if not isinstance(budget, dict):
            raise Pause("服务端额度格式无效。")
        for key in ("remaining", "actual_used_tokens", "unconfirmed_reserved_tokens", "inflight_reserved_tokens", "limit"):
            if key in budget and not (key == "limit" and budget[key] is None):
                if type(budget[key]) is not int or budget[key] < 0:
                    raise Pause("服务端额度格式无效。")
        if "remaining" in budget:
            self.available = budget["remaining"]
        elif "limit" in budget and budget["limit"] is None:
            self.available = None
        self.server_used = budget.get("actual_used_tokens")
        self.server_unconfirmed = budget.get("unconfirmed_reserved_tokens", 0)

    def snapshot(self):
        """Numeric fields only. The two ledgers are independent, not an atomic sum."""
        used, held = self.data["used"], self.data["reserved"]
        local = max(0, self.limit - used - held)
        room = local if self.available is None else min(local, max(0, self.available - used))
        return dict(author_limit=self.limit, author_used=used, author_reserved=held,
                    author_remaining=local, server_used=self.server_used, server_remaining=self.available,
                    server_unconfirmed=self.server_unconfirmed,
                    author_reservable=0 if held or self.server_unconfirmed else room)

    def reserve(self, estimate):
        if self.data["reserved"]:
            raise Pause("上一次编制请求未确认用量，已保留额度，请先对账。")
        balance = self.snapshot()
        if type(estimate) is not int or estimate <= 0 or estimate > balance["author_reservable"]:
            raise BudgetPause(f"外部编制可预留 {balance['author_reservable']} tokens，本次额度不足，未发送模型请求。")
        if self.link:
            self.link.reserve(estimate)
        else:
            self.save(reserved=estimate)

    def settle(self, used):
        if used is not None:
            if not self.data["reserved"] or type(used) is not int or used < 0:
                raise Pause("模型用量回执无效。")
            if self.link:
                self.link.settle(self.data["used"] + used)
            else:
                self.save(used=self.data["used"] + used, reserved=0)
            if self.data["used"] > self.limit or (
                self.available is not None and self.data["used"] > self.available
            ):
                raise BudgetPause("实际用量超过编制额度，停止自动提交。")


class LinkedMeter:
    """Synchronize cumulative counters, never add an RPC reply as a delta.

    A paid call starts only after the service acknowledges its reservation.
    The worker still owns its independent, possibly smaller, author limit.
    """

    def __init__(self, journal, request, parent):
        self.log = journal
        self.request = request
        self.parent = parent
        self.loop = asyncio.get_running_loop()
        self.keys = {}

    async def publish(self, entry, **extra):
        from bonus_agent.author_meter import view_meter

        for attempt in range(3):
            try:
                result = await self.request("bonus_author_usage", **entry, **extra)
                if not result.get("accepted") or result.get("author_meter") != view_meter(entry):
                    raise Pause("编制用量回执与本机记录不同，请核对原案账本。")
                return result
            except TransportError as exc:
                if not exc.retryable or exc.tool_error or attempt == 2:
                    raise
                await asyncio.sleep(0.25 * (attempt + 1))

    async def connect(self, status, *, launching=False):
        from bonus_agent.author_meter import view_meter

        previous = self.log.data.get("meter")
        remote = status.get("budget", {}).get("author_meter")
        if previous:
            if (previous["used"], previous["reserved"]) != (self.log.data["used"], self.log.data["reserved"]):
                raise Pause("本机编制用量与上次同步记录不一致。")
            if self.log.data.get("preparing"):
                # The local prepare marker is cleared durably BEFORE any
                # model request. Its presence proves this call was not sent.
                if remote == view_meter(previous):
                    previous = dict(previous, stage="settle", reserved=0)
                    self.log.save(meter=previous, reserved=0, preparing=False, owe_settlement=True)
                elif remote == self.log.data.get("previous_receipt"):
                    previous = self.log.data.get("previous_meter")
                    self.log.save(meter=previous, reserved=0, preparing=False)
                else:
                    raise Pause("编制预留与服务记录不一致，未启动新的请求。")
            if self.log.data.get("owe_settlement"):
                await self.flush()
                return
            if previous and previous["stage"] == "sync" and remote is None and launching:
                await self.publish(previous, version=status["version"])
                return
        if (view_meter(previous) if previous else None) != remote:
            raise Pause("服务与本机编制用量不同，请使用原服务地址、原编制账本和同一案号。")
        if self.log.data["reserved"]:
            raise Pause("上次编制模型的用量尚未确认，保留预留，不重复计费。")
        if launching and not previous and self.log.data["used"]:
            entry = dict(ledger_id=secrets.token_hex(16), sequence=0, stage="sync",
                         used=self.log.data["used"], reserved=0, run_id="", node_id="")
            self.log.save(meter=entry)
            await self.publish(entry, version=status["version"])

    async def flush(self):
        if self.log.data.get("owe_settlement"):
            receipt = await self.publish(self.log.data["meter"])
            self.log.save(owe_settlement=False)
            return receipt

    def reserve(self, estimate):
        # Invoked in NodeAuthor's SDK thread. A provider may retry within
        # that same thread, before the next async author step.
        from bonus_agent.author_meter import view_meter

        if self.parent.cancelling():
            raise Pause("编制已取消，没有发起新请求。")
        if self.log.data.get("owe_settlement"):
            asyncio.run_coroutine_threadsafe(self.flush(), self.loop).result()
        old = self.log.data.get("meter")
        entry = dict(ledger_id=old["ledger_id"] if old else secrets.token_hex(16),
                     sequence=old["sequence"] + 1 if old else 1, stage="reserve",
                     used=self.log.data["used"], reserved=estimate, **self.keys)
        self.log.save(meter=entry, reserved=estimate, preparing=True,
                      previous_meter=old, previous_receipt=view_meter(old) if old else None)
        asyncio.run_coroutine_threadsafe(self.publish(entry), self.loop).result()
        self.log.save(preparing=False, previous_meter=None, previous_receipt=None)
        if self.parent.cancelling():
            self.settle(self.log.data["used"])
            raise Pause("编制已取消，预留未用于模型请求。")

    def settle(self, total):
        # Persist provider usage before any RPC. The last candidate is also
        # journaled before submission, so an ACK loss need not re-author it.
        entry = dict(self.log.data["meter"], used=total, reserved=0, stage="settle")
        self.log.save(meter=entry, used=total, reserved=0, owe_settlement=True)


class _SourceReads:
    """Persist paid lookup decisions for one node, never pages or model messages."""

    def __init__(self, journal, identity, limit):
        self.log = journal
        self.identity = identity
        self.index = 0
        record = journal.data.get("source_reads")
        self.pages = []
        if record is None:
            return
        if not isinstance(record, dict) or not isinstance(record.get("identity"), str):
            raise Pause("上次原件读取记录损坏，未调用模型。")
        if record["identity"] != identity:
            # A stale poll must not destroy the active node's checkpoint.
            return
        pages = record.get("pages")
        if (not isinstance(pages, list) or not 0 < len(pages) <= limit
                or any(not isinstance(p, dict) or not isinstance(p.get("query"), dict)
                       or set(p) - {"query", "fingerprint"}
                       or ("fingerprint" in p and not re.fullmatch("[0-9a-f]{64}", str(p["fingerprint"])))
                       for p in pages)):
            raise Pause("上次原件读取记录不完整或超过当前读取上限，未调用模型。")
        self.pages = pages

    def _save(self, pages):
        self.log.save(source_reads={"identity": self.identity, "pages": pages})
        self.pages = pages

    def begin(self, query):
        # Write before the first RPC, including settlement of the paid read.
        if self.index == len(self.pages):
            self._save([*self.pages, {"query": query}])
        entry = self.pages[self.index]
        self.index += 1
        if entry["query"] != query:
            raise Pause("上次读取位置与本次原件请求不一致，未调用模型。")
        return entry.get("fingerprint")

    def verified(self, page):
        entry = self.pages[self.index - 1]
        fingerprint = digest(page)
        if "fingerprint" in entry:
            if entry["fingerprint"] != fingerprint:
                raise self.mismatch("与上次读取的内容不同")
            return
        updated = self.pages.copy()
        updated[self.index - 1] = dict(entry, fingerprint=fingerprint)
        self._save(updated)

    def mismatch(self, problem):
        query = self.pages[self.index - 1]["query"]
        ref = query["source"] or "材料目录"
        start = query["start"]
        return SourceRecheck(f"重连后，{ref} 从第 {start} 条开始的原件页{problem}。请核对本案材料版本，未继续调用模型。")


class Driver:
    """Only the Agent advances work. Every reconnect first reconciles with the server."""

    def __init__(self, call, author, journal, poll=2):
        self.call = call
        self.author = author
        self.log = journal
        self.cid = journal.cid
        self.poll = poll
        self.last = None
        self.worker_id = None
        self.source_profile = False
        self.follow = False
        self.deadline_key = None
        self.deadline = None

    async def request(self, name, **args):
        if self.worker_id and name in {"bonus_next_node", "bonus_read_source", "bonus_submit_node", "bonus_author_usage"}:
            args["worker_id"] = self.worker_id
        if asyncio.current_task().cancelling():
            raise asyncio.CancelledError
        started = time.monotonic()
        try:
            data = await self.call(name, case_id=self.cid, **args)
        except TransportError as exc:
            # A human can complete a decision between two polls, even while
            # the previous next_node call is in flight. Never replay that call.
            if (self.follow or name == "bonus_submit_node") and exc.tool_error and not exc.retryable and args.get("run_id"):
                current = await self.request("bonus_status")
                task = current.get("task") or {}
                if not self.follow:
                    # An older server may not advertise cancellation at settlement.
                    # Never suppress a genuine rejection or submit on a replacement run.
                    if task.get("run_id") == args["run_id"] and (task.get("cancelled") or task.get("canceled")):
                        self.log.save(pending=None, candidate=None)
                        raise _StatusChanged(current) from None
                    raise
                replaced = args.get("node_id") and (
                    current.get("status") == "RUNNING"
                    or current.get("node_id") not in (None, args["node_id"])
                )
                if (
                    (current.get("task") or {}).get("run_id") != args["run_id"]
                    or current["status"] not in ACTIVE
                    or replaced
                ):
                    raise _StatusChanged(current) from None
            raise
        if asyncio.current_task().cancelling():
            raise asyncio.CancelledError
        if data.get("case_id", self.cid) != self.cid:
            raise Pause("服务返回的案号不一致。")
        if name in {"bonus_status", "bonus_next_node"} and data.get("node_id"):
            seconds = data.get("remaining_seconds")
            key = ((data.get("task") or {}).get("run_id", data.get("run_id")), data["node_id"])
            if self.deadline_key != key:
                self.deadline_key, self.deadline = key, None
            if seconds is not None:
                if type(seconds) not in (int, float) or not math.isfinite(seconds):
                    raise Pause("节点剩余时间无效。")
                # The server rounds up to full seconds. Allow a second for submission.
                expiry = started + seconds - 2
                self.deadline = expiry if self.deadline is None else min(self.deadline, expiry)
        return data

    async def packet(self, run_id, node):
        if node.get("run_id") != run_id or not node.get("node_id"):
            raise Pause("节点与当前执行编号不匹配。")
        if "json_part" not in node:
            if node.get("next_offset") is not None:
                raise Pause("节点首包不完整。")
            return node
        identity = dict(run_id=run_id, node_id=node["node_id"])
        parts = []
        checksum = node.get("packet_sha256")
        node_name = node["node"]
        offset = 0
        while True:
            part = node.get("json_part")
            if (
                not isinstance(part, str)
                or not part
                or node.get("offset") != offset
                or node.get("packet_sha256") != checksum
                or node.get("node") != node_name
                or any(node.get(k) != v for k, v in identity.items())
            ):
                raise Pause("节点分页错位，请核对服务版本。")
            parts.append(part)
            end = node.get("next_offset")
            if offset + len(part) > 8_000_000 or len(parts) > 400:
                raise Pause("当前节点过大，请先拆分编制任务。")
            if end is None:
                break
            if type(end) is not int or end <= offset:
                raise Pause("节点分页位置无效。")
            if end != offset + len(part):
                # Legacy servers re-mask serialized JSON after slicing at
                # 24000 characters. Offsets refer to the original page. Keep
                # all masks. Only accept a verified overlap on both sides.
                if checksum or end != offset + 24000 or "（本地文件）" not in part or len(part) < 80:
                    raise Pause("节点分页不连续。")
                overlap = await self.request("bonus_next_node", offset=end - 80, **identity)
                if (
                    overlap.get("offset") != end - 80
                    or overlap.get("node") != node_name
                    or any(overlap.get(k) != v for k, v in identity.items())
                    or not overlap.get("json_part", "").startswith(part[-80:])
                ):
                    raise Pause("脱敏分片末尾未通过交叉核对。")
                boundary = overlap["json_part"][80:160]
                if not boundary:
                    raise Pause("缺少下一页的交叉核对内容。")
            else:
                boundary = ""
            offset = end
            node = await self.request("bonus_next_node", offset=offset, **identity)
            if boundary and not node.get("json_part", "").startswith(boundary):
                raise Pause("下一页原文与交叉核对不符。")
        body = "".join(parts)
        if checksum is not None and hashlib.sha256(body.encode()).hexdigest() != checksum:
            raise Pause("节点内容摘要不一致。")
        try:
            obj = json.loads(body)
        except ValueError:
            raise Pause("本节点分片无法还原完整 JSON。") from None
        return dict(**identity, node=node["node"], requirements=obj["requirements"], packet=obj["packet"])

    async def submit(self, run_id, raw, *, status=None):
        node = await self.packet(run_id, raw)
        if self.source_profile:
            node["source_profile"] = True
        event(
            case=self.cid,
            run=run_id,
            status="AUTHORING",
            node=node["node"],
            submitted=self.log.data["submitted"],
        )
        self.log.save(status="AUTHORING", node=node["node"], node_id=node["node_id"])
        keys = dict(run_id=run_id, node_id=node["node_id"])
        if self.log.link:
            self.log.link.keys = keys

        async def settle_current():
            if not self.log.link:
                return
            receipt = await self.log.link.flush()
            if receipt and receipt.get("node_active") is False:
                self.log.save(pending=None, candidate=None)
                current = await self.request("bonus_status")
                if (current.get("status") == "AWAITING_AGENT"
                        and current.get("node_id") == keys["node_id"]
                        and (current.get("task") or {}).get("run_id") == run_id):
                    raise Pause("本次模型用量已结算，服务已停止接收该节点。没有再次提交。")
                raise _StatusChanged(current)

        signature = digest([keys, node["requirements"], node["packet"]])
        saved = self.log.data
        if saved.get("ack") == signature:
            raise Pause("服务重复返回已接收节点，停止重复提交。")
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise Pause("当前节点已到提交时限，未发起模型请求。")
        if saved.get("pending") == signature:
            answer = saved["candidate"]
        else:
            from bonus_agent.node_author import NodeAuthor, ReadRecordError

            # A long poll can span a paid server review. A RUNNING balance
            # belongs to the previous step, even on servers without deadlines.
            status = status or {}
            budget = status.get("budget") or {}
            fresh_balance = "remaining" in budget or (
                self.log.available is None and budget.get("limit") is None
            )
            same_node = (
                status.get("status") == "AWAITING_AGENT"
                and (status.get("task") or {}).get("run_id") == run_id
                and status.get("node_id") == keys["node_id"]
            )
            check = bool(budget.get("inflight_reserved_tokens")) or not (same_node and fresh_balance) or (
                self.deadline is None and bool(self.worker_id or self.source_profile)
            )

            used_at_start = saved["used"]

            async def validate_node():
                current = await self.request("bonus_status")
                task = current.get("task") or {}
                if current.get("controller") != "external" or bool(current.get("agent_dispatch")) != bool(
                    self.worker_id
                ):
                    raise Pause("节点编制方已变更，停止调用模型。")
                # Some legacy status replies omit node_id. Accept those only
                # for the initial balance refresh on an already claimed page.
                if current.get("status") == "AWAITING_AGENT" and not current.get("node_id"):
                    if (self.worker_id or self.source_profile or status.get("node_id")
                            or status.get("status") != "AWAITING_AGENT"
                            or self.log.data["used"] != used_at_start):
                        raise Pause("服务未返回可核对的待办编号，停止追加编制。")
                if (
                    current.get("status") != "AWAITING_AGENT"
                    or task.get("run_id") != run_id
                    or current.get("node_id") not in (None, keys["node_id"])
                ):
                    raise _StatusChanged(current)
                if task.get("cancelled") or task.get("canceled"):
                    raise Pause("任务已取消，停止编制。")
                budget = current.get("budget", {})
                self.log.observe_budget(budget)
                if budget.get("inflight_reserved_tokens"):
                    raise Pause("核算服务仍有在途请求，尚未取得最新余额，未发送编制请求。")
                if self.log.server_unconfirmed:
                    raise Pause("核算服务仍有未确认用量，暂停编制，请先核对。")
                if "remaining" not in budget and (
                    self.log.available is not None or budget.get("limit") is not None
                ):
                    raise Pause("当前节点缺少服务端剩余额度，停止追加编制。")
                event(case=self.cid, run=run_id, node=node["node"], status="BUDGET", **self.log.snapshot())

            async def author_read(params=None):
                # Each MCP request has its own SDK session. Keep the live
                # conversation here, so a lost lookup cannot reissue paid turns.
                for attempt in range(6):
                    try:
                        if attempt or params is None:
                            await validate_node()
                        if self.deadline is not None and time.monotonic() >= self.deadline:
                            raise Pause("节点剩余时间不足，停止追加编制。")
                        if params is None:
                            return
                        return await self.request("bonus_read_source", **keys, **params)
                    except TransportError as exc:
                        if not exc.retryable or exc.tool_error or self.log.data["used"] == used_at_start:
                            raise
                        if self.log.data["reserved"]:
                            raise Pause("上次编制用量尚未核实，请先对账。") from None
                        if attempt == 5:
                            # Don't let client_session or watch restart a paid node.
                            raise TransportError("多次重连仍未读到原件或节点状态，已暂停以免重复计费。") from None
                        delay = 2**attempt
                        if self.deadline is not None and time.monotonic() + delay >= self.deadline:
                            raise Pause("重连时间不足，已保留用量，停止追加编制。") from None
                        event(case=self.cid, retry=attempt + 1, action="节点读取中断，核实原任务后只重试读取。")
                        await asyncio.sleep(delay)

            async def before_request():
                nonlocal check
                await settle_current()
                if check:
                    await author_read()
                check = True
                if self.deadline is not None and time.monotonic() >= self.deadline:
                    raise Pause("节点剩余时间不足，停止追加编制。")
                return self.deadline

            reads = None
            resume_reads = ()
            if isinstance(self.author, NodeAuthor):
                identity = digest([self.cid, signature, node["node"], self.source_profile, self.worker_id])
                reads = _SourceReads(self.log, identity, self.author.max_reads)

            async def read_source(**params):
                nonlocal check
                previous = reads.begin(params) if reads else None
                await settle_current()
                try:
                    source = await author_read(params)
                except TransportError as exc:
                    if previous and exc.tool_error and not exc.retryable:
                        raise reads.mismatch("无法重新读取") from None
                    raise
                if reads:
                    reads.verified(source)
                # Recheck cancellation and the latest balance after replay,
                # before making the first new paid request.
                check = bool(resume_reads) and reads.index == len(resume_reads)
                return source

            if isinstance(self.author, NodeAuthor):
                resume_reads = tuple(p["query"] for p in reads.pages)
                if resume_reads:
                    await validate_node()
                    event(case=self.cid, run=run_id, node=node["node"], status="RESTORING_READS",
                          count=len(resume_reads), action="按已保存的位置重新核对原件，不重复询问模型要读哪些页。")
                try:
                    answer = await self.author(node, read_source, before_request=before_request, resume_reads=resume_reads)
                except ReadRecordError as exc:
                    raise Pause(str(exc)) from None
            else:
                if check and budget:
                    await before_request()
                answer = await self.author(node, read_source)
            if not isinstance(answer, dict) or not answer:
                raise Pause("编制未返回完整候选。")
            if self.log.data["reserved"]:
                raise Pause("本次用量未核实，保留预留额度。")
            pair = digest([node["node"], node["packet"], answer])
            repeats = self.log.data.get("repeats", 0) + 1 if pair == self.log.data.get("pair") else 1
            if repeats >= 3:
                raise DuplicatePause("连续三个相同输入生成相同候选，请检查退回原因。")
            self.log.save(pending=signature, candidate=answer, pair=pair, repeats=repeats, source_reads=None)
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise Pause("节点已到提交时限，停止提交。")
        await settle_current()
        reply = await self.request("bonus_submit_node", **keys, response=answer)
        if not reply.get("accepted") or any(reply.get(k) != v for k, v in keys.items()):
            raise Pause("未取得本节点接收回执。")
        self.log.save(
            pending=None,
            candidate=None,
            ack=signature,
            recoveries=0,
            submitted=self.log.data["submitted"] + 1,
        )

    async def run(self, *, resume=False, start=False, expected_run=None, follow=False, stay=False):
        # Follow alone never launches. Stay consumes the explicit initial action
        # once, then observes jobs started by actual human decisions.
        if follow and (resume or start or expected_run):
            raise Pause("单案跟随只能接收已经启动的任务。")
        if stay and (start == resume or follow or expected_run):
            raise Pause("持续跟随需要指定单案启动或单案续算。")
        follow = follow or stay
        self.follow = follow
        st = await self.request("bonus_status")
        if st.get("controller") != "external":
            raise Pause("案卷由独立网页编制，未接管。")
        self.source_profile = st.get("source_profile") is True
        if st.get("agent_dispatch"):
            if follow:
                raise Pause("服务器已启用常驻 Agent，请使用 --watch，避免重复接单。")
            self.worker_id = self.log.data.get("worker_id") or secrets.token_hex(16)
            self.log.save(worker_id=self.worker_id)
        state = st["status"]
        task = st.get("task") or {}
        run = task.get("run_id")
        if expected_run and (run != expected_run or state not in ACTIVE):
            return st
        allowed = state == "READY" and start
        options = {}
        if resume and not task.get("cancelled") and not task.get("canceled"):
            if state in {"READY_TO_RESUME", "APPROVED", "INTERRUPTED"}:
                allowed = True
            if state == "NEEDS_RECHECK" and not st.get("pending") and not st.get("launch_blocked"):
                check = st.get("recheck")
                if (isinstance(check, dict) and check.get("kind") == "program_update" and st.get("version")
                        and isinstance(check.get("id"), str) and re.fullmatch(r"[0-9a-f]{64}", check["id"])):
                    options["recheck_id"] = check["id"]
                    allowed = True
            if state == "FAILED":
                diag = await self.request("bonus_diagnose")
                allowed = "未及时收到外部 Agent 的节点答复" in diag.get("error", "")
                if not allowed:
                    st["error"] = diag.get("error", "")[:400]
        from bonus_agent.node_author import NodeAuthor

        self.log.link = None
        if isinstance(self.author, NodeAuthor):
            if st.get("author_meter_version") == 1:
                self.log.link = LinkedMeter(self.log, self.request, asyncio.current_task())
                await self.log.link.connect(st, launching=allowed)
            elif self.log.data.get("meter"):
                raise Pause("本案已启用合计记账，服务未返回记账能力，未启动新请求。")
        if allowed:
            if self.log.data.get("recoveries", 0) >= 2:
                raise Pause("多次恢复未产生新提交，请检查服务。")
            budget = st.get("budget") or {}
            self.log.observe_budget(budget)
            if self.log.server_unconfirmed:
                raise Pause("核算服务有请求尚未核实用量，请先核对。")
            # A crashed server may still report the old request as in flight
            # until the next run opens its ledger. Do not launch that run to find out.
            if resume and budget.get("inflight_reserved_tokens"):
                raise Pause("上次模型请求尚未收到用量回执。自动续跑可能重复计费，请先核对账单和案卷用量。")
            if not self.log.snapshot()["author_reservable"]:
                raise Pause("编制额度未核清或不足，未启动任务。")
            if self.log.data.get("launch") != st["version"]:
                self.log.save(launch=st["version"], recoveries=self.log.data.get("recoveries", 0) + 1)
            job = await self.request(
                "bonus_start" if state == "READY" else "bonus_resume", version=st["version"], **options
            )
            if not job.get("accepted") or not job.get("run_id"):
                raise Pause("服务未返回运行编号。")
            run = job["run_id"]
            st = await self.request("bonus_status")
            state = st["status"]
        conflicts = 0
        conflict_key = None
        while True:
            task = st.get("task") or {}
            if st.get("controller", "external") != "external" or (follow and st.get("agent_dispatch")):
                raise Pause("本轮执行或编制方已变更，停止使用旧任务。")
            if task.get("run_id", run) != run:
                if not follow or st.get("controller") != "external" or st.get("case_id") != self.cid:
                    raise Pause("本轮执行已变更，停止使用旧任务。")
                # Only the authenticated case status can announce a replacement.
                # Discard any previous candidate even if its node name is reused.
                run = task.get("run_id")
                self.source_profile = st.get("source_profile") is True
                self.log.save(pending=None, candidate=None)
            if st["status"] in ACTIVE and (task.get("cancelled") or task.get("canceled")):
                raise Pause("任务已取消，停止编制。")
            state = st["status"]
            if "budget" in st:
                self.log.observe_budget(st["budget"])
            mark = (state, st.get("node_id"), task.get("updated_at"), run, self.log.available)
            if mark != self.last:
                self.last = mark
                # Never retain an unacknowledged candidate after a terminal state.
                clear = {}
                if state not in ACTIVE:
                    clear = dict(pending=None, candidate=None, source_reads=None)
                self.log.save(
                    status=state, run_id=run, node=st.get("node"), node_id=st.get("node_id"), **clear
                )
                waiting = {}
                if follow and state in HUMAN:
                    waiting["waiting_for"] = "等待本人答复或确认总额，编制进程将继续跟随。"
                elif follow and state in {"READY_TO_RESUME", "APPROVED"}:
                    waiting["waiting_for"] = "已保存。等待网页或聊天发起下一轮，当前进程不会再次启动任务。"
                event(
                    case=self.cid,
                    status=state,
                    run=run,
                    node=st.get("node"),
                    **self.log.snapshot(),
                    steps=task.get("steps"),
                    submitted=self.log.data["submitted"],
                    **waiting,
                )
            if state not in ACTIVE:
                if follow and state in HUMAN | {"READY_TO_RESUME", "APPROVED"}:
                    # No model calls while the user decides. Re-read the run
                    # identity from the authenticated status, not a chat message.
                    await asyncio.sleep(self.poll * 5)
                    st = await self.request("bonus_status")
                    if st.get("controller") != "external" or st.get("agent_dispatch"):
                        raise Pause("编制方已变更，停止本机跟随。")
                    continue
                if state == "OK":
                    delivery = st.get("delivery")
                    if delivery is not None and delivery.get("status") != "READABLE":
                        raise Pause(st.get("next_action") or "核算已完成，需先核对交付文件。无需重新核算。")
                    version = st["version"]
                    summary = await self.request("bonus_result", view="summary", version=version)
                    export = await self.request("bonus_export", version=version)
                    if any(
                        x.get("version") != version or x.get("status") != "OK" for x in (summary, export)
                    ) or not export.get("sha256"):
                        raise Pause("结果和导出版本不一致。")
                    st.update(summary=summary, download_url=export["download_url"], sha256=export["sha256"])
                    if export.get("download_link"):
                        st["download_link"] = export["download_link"]
                return st
            if not run:
                raise Pause("缺少运行编号。")
            requested_at = time.monotonic()
            try:
                node = await self.request("bonus_next_node", run_id=run)
            except _StatusChanged as changed:
                st = changed.status
                continue
            if node["status"] == "AWAITING_AGENT" and ("requirements" in node or "json_part" in node):
                try:
                    try:
                        await self.submit(run, node, status=st)
                    finally:
                        if self.log.link and self.log.data.get("owe_settlement"):
                            # Cancellation cannot discard a billable response.
                            # A transport failure leaves the durable receipt for reconnect.
                            if asyncio.current_task().cancelling():
                                await asyncio.shield(self.log.link.flush())
                            else:
                                await self.log.link.flush()
                except _StatusChanged as changed:
                    st = changed.status
                    # A normal handoff can race one or two status polls. If
                    # both endpoints keep contradicting each other, neither
                    # ID gives us authority to pause or submit the other one.
                    if (st.get("status") == "AWAITING_AGENT" and st.get("node_id")
                            and (st.get("task") or {}).get("run_id") == run
                            and st["node_id"] != node.get("node_id")):
                        key = run, node.get("node_id"), st["node_id"]
                        conflicts = conflicts + 1 if key == conflict_key else 1
                        conflict_key = key
                        if conflicts >= 3:
                            raise Pause("连续三次核对发现领取和状态查询的待办编号不一致。请检查服务是否连接了同一案卷和进程，再继续。")
                        await asyncio.sleep(min(1, self.poll))
                    else:
                        conflicts = 0
                    continue
                except Exception as exc:
                    # A lost reply may have been accepted. Only an explicit
                    # rejection for our still-pending node can end that wait.
                    if isinstance(exc, ConnectionError):
                        raise
                    if isinstance(exc, TransportError):
                        if exc.retryable or not exc.tool_error or not self.worker_id:
                            raise
                        current = await self.request("bonus_status")
                        if (
                            current.get("status") != "AWAITING_AGENT"
                            or (current.get("task") or {}).get("run_id") != run
                            or current.get("node_id") != node.get("node_id")
                            or not current.get("worker_attached")
                        ):
                            raise
                    if self.worker_id and node.get("run_id") == run and node.get("node_id"):
                        from bonus_agent.context import ContextBudgetError
                        from bonus_agent.llm import LLMError, RunBudgetError
                        from bonus_agent.node_author import NodeWindowError

                        if self.log.data["reserved"] or self.log.server_unconfirmed:
                            reason = "usage_unknown"
                        elif isinstance(exc, SourceRecheck):
                            reason = "source_recheck"
                        elif isinstance(exc, NodeWindowError):
                            reason = "window"
                        elif isinstance(exc, ContextBudgetError):
                            reason = "context"
                        elif isinstance(exc, (BudgetPause, RunBudgetError)):
                            reason = "budget"
                        elif isinstance(exc, DuplicatePause):
                            reason = "repeated"
                        elif isinstance(exc, LLMError):
                            reason = "model"
                        else:
                            reason = "protocol"
                        try:
                            await self.request(
                                "bonus_worker_pause",
                                worker_id=self.worker_id,
                                run_id=run,
                                node_id=node["node_id"],
                                reason=reason,
                            )
                        except TransportError:
                            event(case=self.cid, action="待处理节点可能已变化，请核对暂停状态。")
                    raise
                conflicts = 0
                st = await self.request("bonus_status")
            elif node["status"] == "RUNNING":
                conflicts = 0
                # bonus_next_node already waits up to three seconds. Count
                # that time toward the polling interval, not in addition to it.
                delay = self.poll - (time.monotonic() - requested_at)
                if delay > 0:
                    await asyncio.sleep(delay)
                st = (
                    await self.request("bonus_status")
                    if follow and (node.get("task") or {}).get("run_id", run) != run
                    else node
                )
            else:
                st = await self.request("bonus_status")


def build_author(args, journal):
    from bonus_agent.llm import LLM, load_config
    from bonus_agent.node_author import NodeAuthor

    mode = getattr(args, "author_thinking", "off")
    config = load_config()
    primary = LLM.from_config(args.model, config, _auxiliary=True)
    reasoner = None
    if mode != "off":
        # Load just the approved author route. Do not import the server's
        # reviewer, repair fallback or control flow into this process.
        spec = config["models"][primary.name]
        name = spec.get("think_model") or primary.name
        target = config["models"].get(name)
        if not target or target.get("provider") != spec["provider"]:
            raise Pause("编制思考模型必须已配置，且与主模型使用同一供应商。")
        reasoner = primary if name == primary.name else LLM.from_config(name, config, _auxiliary=True)
        if not reasoner.can_think or reasoner.base_url != primary.base_url:
            raise Pause("请为编制配置同一接口下可以开启思考的模型。")

    return NodeAuthor(
        primary, reserve=journal.reserve, settle=journal.settle,
        thinking=mode, reasoner=reasoner,
        report_route=lambda **info: event(case=journal.cid, status="AUTHOR_PLAN", **info),
    )


async def check_case(args):
    """Read status and original local counters without loading a model or taking a writer lock."""
    from bonus_agent.author_meter import view_meter
    from bonus_agent.commission_chain import source_release

    cid = args.case
    async with MCPTransport(args.url, allow_lan=args.allow_lan) as client:
        journal = Journal(Path(args.state_dir) / digest(client.url)[:24], cid, args.author_limit)
        state = await client.call("bonus_status", case_id=cid)
    if state.get("case_id") != cid:
        raise Pause("服务返回的案号不一致，未读取其他案卷。")
    budget = state.get("budget")
    journal.observe_budget(budget)
    local_code, remote_code = source_release(), state.get("source_release")
    if not isinstance(remote_code, str) or not re.fullmatch("[0-9a-f]{64}", remote_code):
        remote_code = None
    report = dict(case=cid, status=state["status"], round=state.get("round"), controller=state.get("controller"),
                  dispatch=bool(state.get("agent_dispatch")), server_limit=budget.get("limit"),
                  server_used=journal.server_used, server_release=remote_code, worker_release=local_code,
                  same_code=None if not remote_code or not local_code else local_code == remote_code)
    notes = []
    if report["same_code"] is None:
        notes.append("未取得双方源码版本，无法确认部署一致。")
    elif not report["same_code"]:
        notes.append("核算服务和编制端的程序文件不同，请核实版本及重启时间。")
    if state.get("controller") != "external":
        notes.append("当前由网页独立编制，无需启动外部进程。")
        return dict(report, notes=notes)
    try:
        journal.data = journal.read()
    except FileNotFoundError:
        if state["status"] != "READY" or budget.get("author_meter") or journal.server_used:
            notes.append("未找到原编制账本，不能把已用额度当作零。请核对原服务地址和账本目录。")
            return dict(report, notes=notes)
        journal.data = dict(used=0, reserved=0, submitted=0)
    saved = journal.data
    report.update(author_used=saved["used"], author_reserved=saved["reserved"],
                  submitted=saved["submitted"], author_limit=args.author_limit)
    try:
        local = view_meter(saved["meter"]) if saved.get("meter") else None
    except (ValueError, LookupError, TypeError):
        raise Pause("本地用量回执损坏，无法核对。") from None
    if (local != budget.get("author_meter") or (local and
            (local["used"], local["reserved"]) != (saved["used"], saved["reserved"]))
            or saved.get("owe_settlement") or saved.get("preparing")):
        notes.append("两端账本不一致或有未同步回执，不能确认可用余额。")
        return dict(report, notes=notes)
    if not local and saved["used"]:
        notes.append("尚未同步外部用量。下列合计余额按原账本估算，未修改服务。")
    server_reserved = journal.server_unconfirmed + budget.get("inflight_reserved_tokens", 0)
    if saved["reserved"] or server_reserved:
        notes.append("还有预留或未确认用量，请等回执或核对原账本。")
    if (budget.get("scope", "server_only") != "server_only" or budget.get("includes_external_author")
            or (not local and "combined" in budget)):
        notes.append("无法确认服务端余额是否已经扣过编制用量，未推算余额。")
        return dict(report, notes=notes)

    # A sealed, never-started case has a configured limit but no usage file yet.
    fresh = (state["status"] == "READY" and state.get("round") in (None, 0)
             and not any(saved[k] for k in ("used", "reserved", "submitted"))
             and not local and journal.server_used is None and not server_reserved
             and "remaining" not in budget)
    if "limit" not in budget or (journal.server_used is None and not fresh):
        notes.append("核算服务没有提供可核对的完整额度，未推算余额。")
        return dict(report, notes=notes)
    limit = budget["limit"]
    service_room = None if limit is None else max(0, limit - (journal.server_used or 0) - server_reserved)
    if fresh:
        report["server_used"] = 0
    elif journal.available != service_room:
        notes.append(f"核算服务的上限扣除已用和预留后应剩 {service_room}，实际返回 {journal.available}，未推算余额。")
        return dict(report, notes=notes)
    remaining = None if service_room is None else max(0, service_room - saved["used"] - saved["reserved"])
    reserved = server_reserved + saved["reserved"]
    combined = budget.get("combined")
    if local and (not isinstance(combined, dict) or "remaining" not in combined
                  or combined["remaining"] != remaining
                  or combined.get("actual_used_tokens") != journal.server_used + saved["used"]
                  or combined.get("reserved_tokens", reserved) != reserved):
        notes.append("合计用量与双方账本对不上，未推算余额。")
        return dict(report, notes=notes)
    report.update(combined_used=report["server_used"] + saved["used"], combined_reserved=reserved)
    if state["status"] == "READY_TO_RESUME":
        notes.append("已保存答复，当前未运行。明确续算后才能进入下一轮。")
    elif state["status"] == "NEEDS_RECHECK":
        notes.append(state.get("next_action") or "先核对本案的重新核验原因。")
    elif state["status"] in HUMAN:
        notes.append("正在等待本人答复或确认总额。")
    elif state["status"] in ACTIVE:
        notes.append("当前任务已在运行，无需重复启动。")
    return dict(report, synchronized=bool(local), combined_remaining=remaining,
                author_remaining=journal.snapshot()["author_remaining"], notes=notes)


async def sync_usage(args):
    """Migrate only the existing local counter, without loading a model."""
    from bonus_agent.author_meter import view_meter

    cid = args.case
    async with MCPTransport(args.url, allow_lan=args.allow_lan) as client:
        folder = Path(args.state_dir) / digest(client.url)[:24]
        with Journal(folder, cid, args.author_limit) as journal:
            driver = Driver(client.call, None, journal)
            status = await driver.request("bonus_status")
            if (status.get("controller") != "external" or status.get("author_meter_version") != 1
                    or status.get("status") in ACTIVE or not status.get("version")):
                raise Pause("仅能核对支持合计记账的已暂停外部案卷，不会自动启动。")
            if not journal.data.get("meter") and not journal.data["used"]:
                raise Pause("未找到该案的原编制记录，请核对服务地址和账本目录。")
            meter = LinkedMeter(journal, driver.request, asyncio.current_task())
            await meter.connect(status, launching=True)
            current = await driver.request("bonus_status")
            budget = current.get("budget", {})
            if (current.get("version") != status["version"] or not journal.data.get("meter")
                    or budget.get("author_meter") != view_meter(journal.data["meter"])
                    or not budget.get("combined")):
                raise Pause("同步后未取得同版合计回执，请核对原账本，未启动模型。")
            event(case=cid, status="USAGE_SYNCED", author_used=journal.data["used"], **budget["combined"])


async def client_session(args, cid, expected_run=None):
    endpoint = MCPTransport(args.url, allow_lan=args.allow_lan)
    folder = Path(args.state_dir) / digest(endpoint.url)[:24]
    with Journal(folder, cid, args.author_limit) as journal:
        author = build_author(args, journal)
        # A successful status read resets intermittent status failures, but
        # must not mask repeated failures of a different RPC (e.g. submit).
        failures = {}
        stay = getattr(args, "stay", False)
        # Reconnecting replaces Driver, never the caller's launch authority.
        # Consume it before sending, even if the response is lost. An earlier
        # failed call might already have reached the server.
        may_launch = args.start or args.resume
        initial_version = None
        while True:
            rpc = "connect"
            try:
                async with MCPTransport(args.url, allow_lan=args.allow_lan) as client:

                    async def call(name, **params):
                        nonlocal rpc, may_launch, initial_version
                        rpc = name
                        if name in ("bonus_start", "bonus_resume"):
                            if not may_launch or not initial_version or params.get("version") != initial_version:
                                raise Pause("案卷版本已改变。未对新版本重复启动，请先核实当前进度。")
                            may_launch = False
                        result = await client.call(name, **params)
                        failures.pop(name, None)
                        if name == "bonus_status" and may_launch:
                            if result.get("status") in ACTIVE | HUMAN:
                                may_launch = False
                            elif initial_version is None:
                                initial_version = result.get("version")
                        return result

                    agent = Driver(call, author, journal, poll=args.poll)
                    result = await agent.run(
                        resume=args.resume and may_launch,
                        start=args.start and may_launch,
                        expected_run=expected_run,
                        follow=getattr(args, "follow", False) or (stay and not may_launch),
                        stay=stay and may_launch,
                    )
                    state = result["status"]
                    if state == "FAILED" and not result.get("error"):
                        diag = await agent.request("bonus_diagnose")
                        result["error"] = str(diag.get("error", ""))[:400]
                    report = {
                        key: result[key]
                        for key in (
                            "status",
                            "web_url",
                            "web_link",
                            "next_action",
                            "download_url",
                            "download_link",
                            "sha256",
                            "pending",
                            "round",
                        )
                        if key in result
                    }
                    if not args.watch:
                        for key in ("error", "preview_totals", "version"):
                            if result.get(key):
                                report[key] = result[key]
                        if state == "OK":
                            for key in ("projects", "people_count", "pending_category_count", "recipient_count",
                                        "pool", "settlement", "totals"):
                                report[key] = result["summary"].get(key)
                    event(case=cid, **journal.snapshot(), **report)
                    return state
            except TransportError as exc:
                retry = failures.get(rpc, 0)
                if not exc.retryable or retry >= 5:
                    raise
                failures[rpc] = retry + 1
                event(case=cid, retry=retry + 1, action="连接中断，将从服务端核对当前任务及节点。")
                await asyncio.sleep(min(30, 2**retry))


async def _return_receipt(args, folder, cid):
    """Settle an interrupted RPC only. Never build an author or start a run."""
    from bonus_agent.author_meter import view_meter

    journal = Journal(folder, cid, args.author_limit)
    if journal.file.is_symlink() or not journal.file.is_file():
        return
    # Don't create a lock file or contact the server for ordinary old cases.
    saved = await asyncio.to_thread(journal.read)
    if not (saved.get("owe_settlement") or saved.get("preparing")):
        return
    with journal:
        saved = journal.data
        entry = saved.get("meter")
        sent = saved.get("owe_settlement") is True
        preparing = saved.get("preparing") is True
        if not entry or sent == preparing or entry["stage"] != ("settle" if sent else "reserve"):
            return
        local = view_meter(entry)
        async with MCPTransport(args.url, allow_lan=args.allow_lan) as client:
            if folder != Path(args.state_dir) / digest(client.url)[:24]:
                return
            driver = Driver(client.call, None, journal)
            status = await driver.request("bonus_status")
            if (status.get("case_id") != cid or status.get("controller") != "external"
                    or status.get("agent_dispatch") is not True or status.get("author_meter_version") != 1
                    or status.get("status") in ACTIVE or not status.get("status")
                    or (status.get("task") or {}).get("run_id") != entry["run_id"]):
                return
            remote = status["budget"].get("author_meter") or {}
            # A pre-send marker must match exactly. A persisted usage response
            # may match a reservation or a settlement whose ACK was lost.
            if remote != local and not (
                sent and remote.get("stage") == "reserve"
                and remote.get("sequence") == local["sequence"]
                and remote.get("ledger_fingerprint") == local["ledger_fingerprint"]
                and remote["used"] <= local["used"]
            ):
                raise Pause("编制回执与原预留不一致。")
            meter = LinkedMeter(journal, driver.request, asyncio.current_task())
            await meter.connect(status)
            event(case=cid, status="RECEIPT_RETURNED", author_used=journal.data["used"])


async def _return_receipts(args, folder, cases, workers, settling):
    for cid in sorted(cases):
        if cid in workers or not re.fullmatch(r"[0-9a-f]{12}", cid):
            continue
        # Own the same per-case slot as a paid session. A newly discovered
        # live run must wait for this write, not lose its one chance to attach.
        settling.add(cid)
        try:
            await _return_receipt(args, folder, cid)
        except Exception as exc:
            # A revoked, corrupt or unavailable old case cannot stall the queue.
            # No blind polling or unbounded retry of a rejected settlement.
            event(case=cid, status="RECEIPT_PENDING", failure=type(exc).__name__,
                  reason="未完成上次用量核对，请保留原账本，用 --sync-usage 核实。未启动任务。")
        finally:
            settling.discard(cid)


async def watch(args):
    """One task per live case. Human actions stay on the server and issue a new run id."""
    workers = {}
    delayed = 0
    incomplete = False
    folder, sweep = None, None
    finished, settling = set(), set()
    try:
        while not asyncio.current_task().cancelling():
            try:
                async with MCPTransport(args.url, allow_lan=args.allow_lan) as client:
                    queue = await client.call("bonus_worker_jobs")
                # A transport may finish unwinding a cancel scope by returning
                # a response. Do not launch another round during shutdown.
                if asyncio.current_task().cancelling():
                    break
                jobs = {r["case_id"]: r["run_id"] for r in queue["cases"]}
                if queue.get("incomplete") and not incomplete:
                    event(action="有任务的设置文件暂时无法读取。继续处理已核实的任务，下一次查询再核对其余任务。")
                incomplete = bool(queue.get("incomplete"))
                delayed = 0
            except TransportError as exc:
                if not exc.retryable:
                    raise
                delayed = min(60, 2 * delayed + 2)
                event(action="暂时无法读取外部任务，稍后重新连接。", delay=delayed)
                await asyncio.sleep(delayed)
                continue
            if folder is None and getattr(args, "state_dir", None):
                folder = Path(args.state_dir) / digest(client.url)[:24]
                # One startup scan, then only revisit just-retired cases.
                finished.update(path.stem for path in folder.glob("*.json"))
            for cid, (run_id, task) in list(workers.items()):
                if incomplete and cid not in jobs:
                    continue
                # A new id is authoritative. An empty queue by itself can
                # also mean successful completion while export is in flight.
                # Keep the slot until the old writer settles its last call.
                if cid in jobs and jobs[cid] != run_id and not task.done() and not task.cancelling():
                    task.cancel()
                if task.done() and (
                    jobs.get(cid) != run_id or (not task.cancelled() and task.result() == "TRANSPORT_RETRY")
                ):
                    del workers[cid]
                    finished.add(cid)
            for cid, run_id in jobs.items():
                if cid not in workers and cid not in settling:
                    task = asyncio.create_task(safe_session(args, cid, run_id))
                    workers[cid] = (run_id, task)
            if not incomplete and finished and folder is not None and (sweep is None or sweep.done()):
                idle = finished.difference(jobs, workers)
                finished.clear()
                if idle:
                    sweep = asyncio.create_task(_return_receipts(args, folder, idle, workers, settling))
            await asyncio.sleep(args.poll)
    finally:
        active = [task for _, task in workers.values()]
        if sweep is not None:
            active.append(sweep)
        for task in active:
            task.cancel()
        await asyncio.gather(*active, return_exceptions=True)


async def safe_session(args, cid, run_id=None):
    try:
        return await client_session(args, cid, run_id)
    except (Pause, TransportError) as exc:
        if isinstance(exc, TransportError) and exc.retryable:
            event(case=cid, status="TRANSPORT_RETRY", reason="连接未恢复，重新发现任务后核对节点。")
            return "TRANSPORT_RETRY"
        event(case=cid, status="PAUSED", reason=str(exc)[:420])
    except Exception as exc:
        from bonus_agent.llm import LLMError, RunBudgetError

        reason = (
            "请核对编制模型的配置、用量与当前节点。"
            if isinstance(exc, (LLMError, RunBudgetError))
            else "请检查运行环境、网络与本案服务状态。"
        )
        from bonus_agent.context import ContextBudgetError
        from bonus_agent.node_author import CandidateError, NodeWindowError

        if isinstance(exc, (CandidateError, NodeWindowError, ContextBudgetError)):
            reason = str(exc)
        event(case=cid, status="PAUSED", failure=type(exc).__name__, reason=reason)
    return "PAUSED"


def main():
    parser = argparse.ArgumentParser(description="独立运行的奖金 Agent，通过 MCP 编制、核算和核验。")
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument("--case", help="单个已授权的外部案卷")
    which.add_argument("--watch", action="store_true", help="接收服务端明确派发的运行中任务")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true", help="只读核对部署版本、案卷和原账本，不加载模型、不启动任务")
    action.add_argument("--sync-usage", action="store_true", help="仅同步原编制账本到已停案卷，不加载模型或启动核算")
    action.add_argument("--resume", action="store_true", help="按已授权检查点恢复，拒绝盲重试")
    action.add_argument("--start", action="store_true", help="仅当 READY 时按当前版本启动一次")
    action.add_argument(
        "--follow",
        action="store_true",
        help="仅跟随本案已启动的外部任务，业务确认时只读等待，适用于未启用常驻派发的服务",
    )
    parser.add_argument("--stay", action="store_true",
                        help="与单案 --start 或 --resume 配合。仅发起一次，之后等待用户确认并跟随服务端的新轮次。")
    parser.add_argument("--model", default="deepseek-flash")
    parser.add_argument("--author-thinking", choices=("off", "repair", "adaptive"), default="off",
                        help="外部编制思考模式。repair 处理业务反例，adaptive 也处理复杂公式和答复绑定。")
    parser.add_argument("--author-limit", type=int, required=True, help="每案本地累计编制 token 额度")
    parser.add_argument("--state-dir", type=Path, default=Path.home() / ".bonus-agent" / "workers")
    parser.add_argument("--url", default="http://127.0.0.1:18080/internal/cases/mcp")
    parser.add_argument("--allow-lan", action="store_true")
    parser.add_argument("--poll", type=int, default=3, choices=range(1, 61), metavar="1-60")
    args = parser.parse_args()
    if args.author_limit <= 0 or (args.watch and (args.resume or args.start or args.follow or args.sync_usage or args.check)):
        parser.error("需要正数额度。常驻模式只领取已启动的任务。")
    if args.stay and (not args.case or not (args.start or args.resume)):
        parser.error("--stay 需要同时指定 --case 和 --start 或 --resume。")
    if args.case and not re.fullmatch("[a-f0-9]{12}", args.case):
        parser.error("请提供服务端返回的 12 位案卷编号。")
    try:
        if args.check:
            event(**asyncio.run(check_case(args)))
        elif args.sync_usage:
            asyncio.run(sync_usage(args))
        elif args.watch:
            asyncio.run(watch(args))
        else:
            state = asyncio.run(safe_session(args, args.case))
            if state not in HUMAN | {"OK"}:
                return 2
    except (Pause, TransportError) as exc:
        event(status="PAUSED", reason=str(exc))
        return 2
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
