"""The optional Agent has case-local editor capabilities and no approval authority."""

from __future__ import annotations

import base64
import binascii
import json
import re

from bonus_agent import case as cs, commission_revision as cr
from bonus_agent.case_service import (
    approval_request_id,
    safe_name,
    load_questions,
    _waiting_questions,
    material_inventory,
    norm_period,
    pending_launch_notice,
    pending_materials,
    stopped_round,
)
from bonus_agent.infra.atomic import storage_denial, write_text
from bonus_agent.material_roles import material_role_report


EXTERNAL_BUDGET_NOTE = "这里只显示核算服务的用量和额度，不含外部编制和聊天用量。"


def compare_input_lists(previous, current):
    """Compare the two active inventories as multisets. Never infer a rule."""
    from collections import defaultdict

    def group(files):
        groups = defaultdict(list)
        names = {}
        for row in files:
            name = row["name"]
            key = (row["sha256"], row["bytes"])
            if name in names:
                raise ValueError("同一清单含重复路径，请先核对原件。")
            groups[key].append(name)
            names[name] = key
        return groups, names

    a, old = group(previous)
    b, new = group(current)
    same = 0
    renamed, copies = [], []
    for key in sorted(a.keys() | b.keys()):
        x, y = sorted(a.get(key, ())), sorted(b.get(key, ()))
        same += min(len(x), len(y))
        if len(x) == len(y) == 1 and x != y:
            renamed.append(dict(previous=x[0], current=y[0]))
        if max(len(x), len(y)) > 1:
            copies.append(dict(previous=x, current=y))
    return dict(
        previous_count=len(previous), current_count=len(current), matching_content_count=same,
        renamed=renamed, duplicate_groups=copies,
        same_name_changed=sorted(n for n in old.keys() & new.keys() if old[n] != new[n]),
        previous_only=sorted(n for n in old.keys() - new.keys() if old[n] not in b),
        current_only=sorted(n for n in new.keys() - old.keys() if new[n] not in a),
    )


def _page(items, offset, limit):
    if offset < 0 or not 1 <= limit <= 50:
        raise ValueError("起点不能为负，每次可读 1 到 50 项。")
    return dict(
        items=items[offset : offset + limit],
        count=len(items),
        offset=offset,
        next_offset=offset + limit if offset + limit < len(items) else None,
    )


def _message(value, limit):
    text = str(value).strip()
    if not text or len(text) > limit:
        raise ValueError(f"请填写 1 至 {limit} 字的具体说明。")
    return text


def _waiting(out, obj, meta):
    state = cr.state_of(obj) or {}
    withdrawn = {q["id"] for q in state.get("questions", []) if q.get("withdrawn")}
    return [
        q
        for q in _waiting_questions(load_questions(out), obj, meta.get("period"))
        if q["id"] not in withdrawn
    ]


def _failed_checkpoint(out, task, obj, revision, period):
    """Report an uncommitted stop only for the current run and unchanged inputs."""
    if (
        task.get("status") != "failed"
        or task.get("phase") != "calculation"
        or not task.get("run_id")
        or task.get("cancelled")
    ):
        return None
    # The complete checkpoint can be large. Never read it in the normal
    # polling path or treat it as a substitute for a verified case snapshot.
    path = out / "commission_checkpoint.json"
    try:
        live = json.loads(path.read_text(encoding="utf8"))
        if not isinstance(live, dict) or live.get("status") != "FAILED":
            return None
        if live.get("revision_id", "") != (revision or {}).get("id", ""):
            return None
        saved_period = live.get("partition_parent_period") or live.get("period")
        if saved_period and period and norm_period(saved_period) != norm_period(period):
            return None
        number = cs.new_round(obj, {})["n"]
        if "attempt_run_id" in live or "attempt_round" in live:
            if live.get("attempt_run_id") != task["run_id"] or live.get("attempt_round") != number:
                return None
        else:
            # Legacy checkpoints lack a run ID. Require the final stop to
            # fall inside the same persisted failed task's execution window.
            from datetime import datetime

            receipt = out.parent / "task.json"
            if json.loads(receipt.read_text(encoding="utf8")) != task:
                return None
            stop = live["events"][-1]
            if stop.get("node") != "stop" or stop.get("status") != "FAIL" or stop.get("round") != number:
                return None
            started = datetime.fromisoformat(task["started"]).timestamp()
            stamp = live["checkpoint_at"]
            if not started <= stamp <= receipt.stat().st_mtime + 1:
                return None
            if stamp <= (cr.state_of(obj) or {}).get("checkpoint_at", 0):
                return None
        if live.get("questions", []) != load_questions(out):
            return None
        if live.get("files"):
            from bonus_agent.material_roles import active_material_paths

            if live["files"] != cs.fingerprint(active_material_paths(out.parent)):
                return None
        return number, str(live.get("error") or "本轮核算未完成。")[:800]
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError):
        return None


def _question_details(q):
    # Current case writers nest financial explanations in diagnosis. Older
    # cases put these fields directly on the question.
    diagnosis = q.get("diagnosis") or {}
    return {
        k: value
        for k in ("identified", "missing", "impact", "example", "related_material", "source", "evidence")
        if (value := q.get(k) or diagnosis.get(k))
    }


def _pending_approval(obj):
    from bonus_agent.web import pending_basis_confirmations

    item = next(iter(pending_basis_confirmations(obj)), None)
    if not item:
        return {}
    return dict(preview_totals=NamedValues(item[1].get("totals", {})), approval="需要用户核对本版总额")


def _matches_preview_task(cid, task, fixed, last, approval):
    """A request can identify the worker that stopped, but cannot stand in for its outcome."""
    run_id = task.get("run_id")
    if (not run_id or task.get("cancelled") or task.get("canceled")
            or fixed.get("attempt_round") != last.get("n") or last.get("status") != "AWAITING_TOTAL_CONFIRMATION"):
        return False
    if (task.get("status") == "done" and task.get("phase") == "calculation"
            and task.get("result") == last["status"] and fixed.get("attempt_run_id") == run_id):
        return True
    # The Web confirmation owns a new job. If the service restarted after
    # recording the decision, task.json may still describe that exact request.
    return bool(approval and task.get("phase") == "approval" and task.get("status") == "interrupted"
                and not task.get("result") and task.get("approval_request_id") == approval_request_id(
                    cid, run_id, approval["by"], approval["scheme"], approval["token"]))


def _upgrade_recheck(result, err, out, obj, meta, waiting):
    """Offer one explicit replay of a sealed preview. Never create an approval."""
    from bonus_agent.adaptive_audit import deep_receipt
    from bonus_agent.commission_artifacts import verify_for_delivery
    from bonus_agent.commission_chain import ADAPTIVE_MODE
    from bonus_agent.recovery import fingerprint

    reply = dict(result, status="NEEDS_RECHECK", next_action=str(err))
    task = result["task"]
    fixed = cr.state_of(obj)
    last = obj["rounds"][-1]
    approved = fixed.get("status") == "APPROVED"
    if approved:
        reply["next_action"] = "程序已更新。请先核对本轮总额确认记录、核算依据和中断任务，本次未启动人员核算。"
    if result["controller"] != "external" or last.get("model") != "mcp-author":
        return reply
    if notice := pending_launch_notice(result["budget"], external=True):
        return dict(reply, launch_blocked=True, launch_notice=notice, next_action=notice)
    if result["budget"].get("combined", result["budget"]).get("remaining") == 0:
        return dict(reply, launch_blocked=True, next_action="本案模型额度已用完，请先核对用量。")
    if (waiting or fixed.get("mode") != ADAPTIVE_MODE or not last.get("source_inputs")
            or not fixed.get("profile") or fixed["profile"] != last.get("execution_profile")
            or not deep_receipt(fixed.get("receipts", {}).get("basis_review"))):
        return reply
    confirmations = [a for a in obj.get("total_confirmations", []) if a.get("round") == last["n"]]
    approval = fixed.get("approval")
    if approved:
        # Require the original exact human entry for this round, in addition
        # to approval_matches and prior_approved_basis checked by _status.
        if (not approval or confirmations != [approval] or approval.get("status") != "PASS"
                or not all(approval.get(k) for k in ("by", "at", "scheme", "token", "contract"))
                or approval.get("basis_revision") != fixed.get("basis_revision", "")):
            return dict(reply, next_action="本轮总额确认记录与报表版本不一致，请核对原审批记录。")
    elif approval or confirmations or not _pending_approval(obj):
        return reply
    if not _matches_preview_task(result["case_id"], task, fixed, last, approval):
        return reply
    try:
        # Restrict the upgrade shortcut to the same sealed request. Cases
        # revised since creation retain the existing manual recheck path.
        # Store.create omits blank optional strings from meta.json.
        keys = ("name", "scenario", "mode", "memory", "period", "execution", "controller")
        request = {k: meta.get(k) for k in keys}
        request.update(award_target=meta.get("award_target", ""), organization_scope=meta.get("organization_scope", ""))
        if (fingerprint(request) != meta.get("creation_digest")
                or norm_period(meta.get("period")) != norm_period(fixed.get("period"))
                or (meta.get("award_target") or "") != (fixed.get("award_target") or "")
                or (meta.get("organization_scope") or "") != (fixed.get("business_scope") or {}).get("organization", "")):
            return dict(reply, next_action="无法核对原建案设置，请先检查期间、奖项、部门和编制方式。")
        files = material_inventory(out.parent)
        if (not files or fingerprint(files) != meta.get("agent_material_digest")
                or len(files) != len(fixed.get("files", {}))
                or any(fixed["files"].get(row["name"].split("/")[-1]) != row["sha256"] for row in files)):
            return dict(reply, next_action="本次参与核算的材料与已确认清单不一致，请先核对文件名和内容。")
        checkpoint = json.loads((out / "commission_checkpoint.json").read_text(encoding="utf8"))
        if checkpoint != fixed:
            return dict(reply, next_action="保存的进度与本轮预核算不一致，请先核对最近一轮的记录。")
        outputs = last.get("outputs") or {}
        cs.check_output_files(out, outputs)
        if not outputs.get("basis") or outputs["basis"][0] != "总额预核算.xlsx":
            return dict(reply, next_action="缺少本轮总额预核算文件记录，请先核对本轮底稿。")
        verify_for_delivery(out, fixed)
    except cs.ConfirmError as exc:
        return dict(reply, next_action=str(exc))
    except (OSError, ValueError):
        return dict(reply, next_action="无法核实本轮保存的计算依据，请检查案卷文件是否完整、可读。")
    # Case versions exclude the executable. Pin both across status and launch.
    action = fingerprint([result["case_id"], result["version"], fixed["basis_digest"], err.profile,
                          task["run_id"], approval])
    if approved:
        return dict(reply, recheck=dict(kind="program_update", id=action), recheck_stage="after_confirmation",
                    next_action="总额已确认，程序随后升级。明确要求继续后会复算原件、规则和各项金额，可能使用本案额度。"
                                "核对一致后继续人员核算。若核算依据或金额有变化，请本人核对新版总额。")
    return dict(reply, recheck=dict(kind="program_update", id=action),
                next_action="程序已升级。明确要求续算后，按本版材料重新核验，必要时会使用模型额度。通过后仍需本人确认总额。")


class NamedValues(dict):
    """Only mark maps keyed by business labels, never arbitrary metadata.

    Their keys are data. Each value still goes through the normal redaction rules.
    """


def _expression_path(value):
    # Numeric operand indices and field identifiers are part of the formula.
    # Never carry string filesystem paths, directory separators or traversal.
    return isinstance(value, list) and all(
        type(part) is int and part >= 0
        or isinstance(part, str) and re.fullmatch(r"[\w-]{1,128}", part)
        for part in value
    )


def _clean(obj):
    # Never echo server input paths, provider settings, actual prompts, or full logs.
    if isinstance(obj, dict):
        return {
            k: _clean(v)
            for k, v in obj.items()
            if isinstance(obj, NamedValues)
            or (k == "path" and _expression_path(v))
            or k
            not in {
                "path",
                "rule_store",
                "api_key",
                "prompt",
                "raw_response",
                "original_path",
                "reference_archive",
            }
        }
    if isinstance(obj, list):
        return [_clean(v) for v in obj]
    if isinstance(obj, str):
        return re.sub(r"(?i)(?:[a-z]:[\\/]|/home/|/Users/)[^\n，；]+", "（本地文件）", obj)
    return obj


class AgentCases:
    def __init__(self, service, account, *, agent_dispatch=False):
        self.service, self.account = service, account
        self.store = service.store
        self.agent_dispatch = agent_dispatch
        self.actor()
        from bonus_agent.commission_chain import source_release
        self.source_release = source_release()

    def actor(self):
        info = self.store.users.load().get(self.account)
        if not info or "editor" not in info.get("roles", ()):
            raise PermissionError("Agent 没有关联有效的核算账号。")
        return dict(name=self.account, roles=["editor"], display="Agent · " + self.account)

    def can_share(self, meta, user):
        return (
            user["name"] == self.account
            and "editor" in user["roles"]
            and meta.get("mode") == "author"
            and meta.get("execution") == "adaptive"
            and (
                meta.get("owner_id") == self.account
                or (not meta.get("owner_id") and len(self.store.users.load()) == 1)
            )
        )

    def share(self, cid, user, grant):
        with self.service.gate(cid):
            meta = self.store.meta(cid)
            if not self.can_share(meta, user):
                raise PermissionError("只有案卷所属账号可以变更 Agent 访问。")
            self.service.idle(cid)
            with cs.case_lock(self.store.dir(cid) / "out"):
                if not grant:
                    meta["controller"] = "internal"
                meta["agent_user"] = self.account if grant else ""
                self.store.save_meta(cid, meta)
                self.store.audit(
                    cid, user["display"], "授权 Agent 访问本案" if grant else "撤回 Agent 访问本案"
                )

    def handover(self, cid, user, version, controller):
        with self.service.gate(cid):
            self.service.idle(cid)
            meta = self.store.meta(cid)
            if user["name"] != meta.get("owner_id", self.account) or not self.can_share(meta, user):
                raise PermissionError("仅案卷所有者可切换编制方。")
            if controller not in ("internal", "external") or (
                controller == "external" and meta.get("agent_user") != self.account
            ):
                raise PermissionError("请先授权 Agent 访问本案。")
            with cs.case_lock(self.store.dir(cid) / "out"):
                if self.service.version(cid) != version:
                    raise RuntimeError("进度已改变，请刷新后再切换编制方。")
                if self._status(cid, meta)["status"] in (
                    "OK",
                    "AWAITING_TOTAL_CONFIRMATION",
                    "APPROVED",
                ):
                    raise RuntimeError("本案已到总额确认或已完成。如需修改，请先登记修订。")
                meta["controller"] = controller
                self.store.save_meta(cid, meta)
                self.store.audit(cid, user["display"], "切换编制方", controller=controller)

    def worker_jobs(self):
        """Discover current runs only; the worker must still re-check the run at each node."""
        if not self.agent_dispatch:
            raise PermissionError("未启用常驻 Agent。")
        user = self.actor()
        runner = self.service.runner
        with runner.lock:
            candidates = [
                (cid, job) for cid, job in runner.jobs.items()
                if job.external is not None and job.status == "running" and not job.cancel
            ]
        # Never hold the runner lock while acquiring a case gate. start() uses
        # the other order. A replacement may have arrived since the snapshot.
        cases = []
        incomplete = False
        for cid, job in sorted(candidates):
            with self.service.gate(cid):
                if runner.jobs.get(cid) is not job or job.status != "running" or job.cancel:
                    continue
                try:
                    meta = self._access(cid)
                    shared = meta.get("controller") == "external" and self.can_share(meta, user)
                except PermissionError as exc:
                    # Omit the inaccessible case either way. Only a storage
                    # failure means the queue cannot prove a run has retired.
                    incomplete |= storage_denial(exc)
                    continue
                if shared:
                    cases.append(dict(case_id=cid, run_id=job.run_id))
        return {"cases": cases, "incomplete": True} if incomplete else {"cases": cases}

    def node(self, cid, run_id, operation, *, worker_id='', **fields):
        import time

        deadline = time.monotonic() + 3
        while True:
            with self.service.gate(cid):
                meta = self._access(cid)
                job = self.service.runner.jobs.get(cid)
                if (
                    not job
                    or not run_id
                    or run_id != job.run_id
                    or not job.external
                    or meta.get("controller") != "external"
                ):
                    raise ValueError("请查询 bonus_status，使用本案外部编制任务的最新 run_id。")
                if self.agent_dispatch:
                    # This is a writer lock, not an additional credential. The MCP
                    # identity and case authorization were verified above.
                    if not re.fullmatch(r"[a-f0-9]{32}", worker_id):
                        raise ValueError("此案由常驻 Agent 编制，聊天端请使用 bonus_status 查看进度。")
                    attached = getattr(job, "worker_id", None)
                    if attached is None and operation == "read" and not fields.get("offset"):
                        job.worker_id = worker_id
                    elif attached != worker_id:
                        raise ValueError("本轮已有其他 Agent 或尚未领取，不能跨进程提交。")
                if operation == "read":
                    data = job.external.read(**fields, claim=True)
                    if data:
                        return dict(case_id=cid, status="AWAITING_AGENT", **data)
                    if not self.service.runner.running(cid) or time.monotonic() >= deadline:
                        status = self._status(cid, meta)
                        if status["status"] != "AWAITING_AGENT":
                            return status
                        # A node arrived between the last empty read and status.
                        # The status only has its identity; fetch the real page.
                        continue
                elif operation == "source":
                    return job.external.source(**fields)
                elif operation == "reserve":
                    # Hold the same case gate and node lock through admission.
                    # A cancellation, expiry or handoff cannot admit a stale model call.
                    with job.external.condition:
                        if (job.status != "running" or not job.external.wait_status()
                                or job.external.claimed_node != fields["node_id"]):
                            raise ValueError("只能为本轮已领取且仍在等待的编制节点预留额度。")
                        return self._record_meter(cid, run_id=run_id, stage=operation, **fields)
                elif operation == "submit":
                    if self.service.budget(cid).get("author_meter", {}).get("reserved"):
                        raise ValueError("本次编制用量尚未结算，暂不能交给复核。")
                    return job.external.submit(**fields)
                elif operation == "pause" and self.agent_dispatch and job.status == "running":
                    return job.external.pause(**fields)
                else:
                    raise ValueError("未知的节点操作。")
            job.external.wait_for_node(min(0.5, max(0.0, deadline - time.monotonic())))

    def _record_meter(self, cid, **fields):
        from bonus_agent.author_meter import update_meter, view_meter

        budget = self.service.budget(cid)
        if "actual_used_tokens" not in budget:
            raise ValueError("服务用量账本还没有建立，不能登记编制。")
        if fields["stage"] == "reserve" and (
                budget.get("inflight_reserved_tokens") or budget.get("unconfirmed_reserved_tokens")):
            raise ValueError("核算服务仍有在途请求或用量待确认，未允许编制。")
        path = self.store.dir(cid) / ".model_budget" / "author.json"
        entry = update_meter(path, remaining=budget.get("remaining"), **fields)
        return dict(case_id=cid, accepted=True, author_meter=view_meter(entry))

    def author_usage(self, cid, *, stage, run_id, node_id, worker_id, version, **fields):
        if stage == "reserve":
            return self.node(cid, run_id, stage, worker_id=worker_id, node_id=node_id, **fields)
        with self.service.gate(cid):
            meta = self._access(cid)
            if stage == "sync":
                # A single migration before the owner asks to resume a
                # legacy case. Never let an idle sync replace another ledger.
                self.service.idle(cid)
                if (meta.get("controller") != "external" or not version or self.service.version(cid) != version
                        or not fields["used"]):
                    raise ValueError("请核对原案版本和原编制历史用量。")
            elif stage != "settle":
                raise ValueError("无效的编制用量操作。")
            # A provider may reply after cancellation or restart. Only a
            # matching durable reservation can be settled. No job is launched.
            receipt = self._record_meter(cid, run_id=run_id, node_id=node_id, stage=stage, **fields)
            if stage == "settle":
                job = self.service.runner.jobs.get(cid)
                pending = (job.external.wait_status() if job and job.run_id == run_id
                           and job.status == "running" and job.external else None)
                # Hints only. The regular submit path still checks ownership and expiry.
                receipt["node_active"] = bool(pending and pending["node_id"] == node_id
                                              and pending["node_claimed"] and pending["remaining_seconds"] > 0)
            return receipt

    def _access(self, cid):
        self.actor()
        if not re.fullmatch("[a-f0-9]{12}", cid):
            raise PermissionError("未授权访问。")
        try:
            meta = self.store.meta(cid)
        except (KeyError, FileNotFoundError):
            raise PermissionError("未授权访问。") from None
        if meta.get("agent_user") != self.account or meta.get("mode") != "author":
            raise PermissionError("未授权访问。")
        return meta

    def create(self, request_id, **fields):
        request_id = _message(request_id, 100)
        if not fields.get("period"):
            raise ValueError("请明确本次核算期间。")
        cid = self.service.create(self.actor(), fields, request_id=request_id,
                                  default_controller="external" if self.agent_dispatch else "internal")
        return self.status(cid)

    def _context(self, cid):
        d = self.store.dir(cid)
        obj = cs.load_case(d / "out", lightweight=True) or {}
        last = (obj.get("rounds") or [{}])[-1]
        return d, obj, last

    def _status(self, cid, meta, *, check_delivery=True):
        task = self.service.task(cid)
        # The review can settle and publish a new author task during a read.
        # Sample the balance after observing that task, never before it.
        running = self.service.runner.running(cid)
        job = self.service.runner.jobs[cid] if running else None
        pending = job.external.wait_status() if job and job.external else None
        result = dict(
            case_id=cid,
            controller=meta.get("controller", "internal"),
            chat_decisions=getattr(self, "chat_decisions", False),
            source_release=self.source_release,
            web_url=f"/cases/{cid}",
            task=task,
            budget=self.service.budget(cid),
            period=meta.get("period"),
            scenario=meta.get("scenario"),
            organization=meta.get("organization_scope", ""),
            award=meta.get("award_target", ""),
        )
        if result["controller"] == "external":
            result["source_profile"] = True
            result["author_meter_version"] = 1
            # Scope the public view only. The shared service ledger and the
            # version bound to a user's decision remain unchanged.
            result["budget"] = dict(
                result["budget"], scope="server_only", includes_external_author=False,
                includes_chat=False,
                note=("请使用 combined 查看编制与核算合计，remaining 单项只扣核算服务。合计不含聊天。"
                      if result["budget"].get("combined") else EXTERNAL_BUDGET_NOTE),
            )
        dispatched = self.agent_dispatch and result["controller"] == "external"
        if dispatched:
            result["agent_dispatch"] = True
        if running:
            if dispatched:
                result["worker_attached"] = bool(getattr(job, "worker_id", None))
            if job.cancel:
                return dict(result, status="RUNNING", progress="正在停止，等待当前步骤结束。",
                            next_action="已收到停止请求，请等待保存完成。不要再领取或提交节点。")
            if task.get("phase") == "approval" and not pending:
                return dict(result, status="RUNNING", progress=job.message,
                            next_action="已受理总额确认请求，正在复算。请等待本次核验结果，不要重复确认。")
            if pending:
                return dict(
                    result,
                    status="AWAITING_AGENT",
                    **pending,
                    next_action=(
                        "已启用常驻 Agent。聊天端只查进度，不要重复编制或启动。若进度没有变化，请检查常驻进程。"
                        if dispatched else "调用 bonus_next_node 领取当前编制任务，查证原件后提交候选。"
                    ),
                )
            return dict(
                result, status="RUNNING", progress=job.message,
                next_action=(
                    "已启用常驻 Agent。聊天端只查进度，不要重复编制或启动。"
                    if dispatched else "查询进度，无需再次启动。"
                ),
            )
        d, obj, last = self._context(cid)
        out = d / "out"
        result.update(version=self.service.version(cid), round=last.get("n", 0))
        roles = material_role_report(d)
        settings = self.service.runner.period_report(cid, meta)
        if not any((d / "materials").iterdir()):
            return dict(result, status="NEEDS_MATERIALS", next_action="请上传本期材料。")
        if roles["reports"] or roles["stale"] or roles["errors"]:
            return dict(
                result,
                status="NEEDS_MATERIAL_REVIEW",
                next_action="请在网页核对参考答案和输入材料的用途。",
            )
        pending = pending_materials(d, meta)
        if pending is not None:
            if not pending:
                return dict(
                    result, status="NEEDS_MATERIALS", next_action="没有参与计算的原件，请补充本期输入。"
                )
            return dict(
                result,
                status="NEEDS_MATERIAL_CONFIRMATION",
                uploaded_count=len(pending),
                next_action="请核对本批计划上传的完整清单。传齐后调用 bonus_finalize_materials 或在网页确认材料。"
                "尚未启动核算。",
            )
        if settings and meta.get("period_confirmation") != settings["signature"]:
            return dict(
                result,
                status="NEEDS_SETTINGS",
                next_action="请在网页核对本期与材料声明的期间。",
                selected=settings["selected"],
                declared=settings["declared"],
            )
        fixed = cr.state_of(obj) or {}
        from bonus_agent.adaptive_memory import experience_summary
        if summary := experience_summary(obj):
            result["experience"] = summary
        state = last.get("status", "READY")
        if stopped_round(last, fixed, task):
            state = "STOPPED"
        revision = cr.active(cr.load(out))
        waiting = _waiting(out, obj, meta)
        if not waiting and (failed := _failed_checkpoint(out, task, obj, revision, meta.get("period"))):
            number, error = failed
            result.update(saved_round=result["round"], round=number, unsaved_error=error)
            return dict(
                result,
                status="FAILED",
                next_action=(
                    f"第 {number} 轮失败，本轮停止原因已记录，正式案卷仍是第 {result['saved_round']} 轮。"
                    "请先用 bonus_diagnose 核对本轮错误和用量，避免重复启动。"
                ),
            )
        if revision and (
            revision["id"] != fixed.get("revision_id") or revision.get("status") == "REVISION_PENDING"
        ):
            state = "REVISION_PENDING"
        elif state in ("OK", "AWAITING_TOTAL_CONFIRMATION", "APPROVED"):
            try:
                cs.require_active_snapshot(out, obj)
                cr.validate_current(out, obj, final=state == "OK")
            except cr.ExecutionProfileChanged as err:
                return _upgrade_recheck(result, err, out, obj, meta, waiting)
            except cs.ConfirmError as err:
                return dict(result, status="NEEDS_RECHECK", next_action=str(err))
            # Approval is committed after the calculation round. A stop or
            # restart in between leaves that immutable round at AWAITING.
            if state != "OK" and fixed and (fixed.get("status") == "APPROVED" or state == "APPROVED"):
                from bonus_agent.commission_chain import execution_profile, prior_approved_basis

                if (fixed.get("status") != "APPROVED" or not last.get("source_inputs")
                        or not cr.approval_matches(fixed) or not prior_approved_basis(fixed, obj)):
                    return dict(result, status="NEEDS_RECHECK",
                                next_action="本版总额确认记录缺失或与核算依据不一致，请先核对原审批记录。")
                profile = execution_profile(fixed.get("mode", "sales_commission_v1"))
                if fixed.get("profile") != profile:
                    return _upgrade_recheck(result, cr.ExecutionProfileChanged(profile), out, obj, meta, waiting)
                state = "APPROVED"
            elif state == "AWAITING_TOTAL_CONFIRMATION":
                result.update(_pending_approval(obj))
        if waiting and state not in ("REVISION_PENDING", "OK", "AWAITING_TOTAL_CONFIRMATION"):
            state = "NEEDS_CONFIRMATION"
            result["pending"] = len(waiting)
        elif task.get("status") == "interrupted" and state not in ("OK", "AWAITING_TOTAL_CONFIRMATION", "APPROVED"):
            state = "INTERRUPTED"
        elif state == "NEEDS_CONFIRMATION":
            state = "READY_TO_RESUME"
        elif task.get("status") == "failed" and state in ("READY", "STOPPED"):
            state = "FAILED"
        next_action = {
            "OK": "金额已核验。查询结果或下载底稿时会再次核对交付文件。",
            "NEEDS_CONFIRMATION": "读取当前问题，请用户核对业务口径。",
            "READY_TO_RESUME": "已收到答复。用户要求继续时用当前版本调用 bonus_resume。",
            "AWAITING_TOTAL_CONFIRMATION": "请用户在网页核对并确认总额。",
            "APPROVED": "本版总额已确认。用户要求继续时用当前版本调用 bonus_resume，无需重复确认。",
            "FAILED": "先查看诊断和证据，避免重复提交相同尝试。",
            "INTERRUPTED": "上次作业中断，可从已保存的检查点继续。",
        }.get(state, "从当前材料和已保存的节点开始或继续。")
        if state == "STOPPED":
            result["stop_reason"] = "user_request"
            next_action = "已按要求停止，进度已保存。只有用户明确要求继续时，才用当前版本调用 bonus_resume。"
        if state == "OK" and check_delivery:
            result["delivery"] = self.service.delivery(cid, obj, version=result["version"])
            if result["delivery"]["status"] == "UNVERIFIED":
                next_action = "核算已完成，交付文件暂不可用。" + result["delivery"]["message"]
        if result["chat_decisions"] and state in ("NEEDS_CONFIRMATION", "AWAITING_TOTAL_CONFIRMATION"):
            next_action = "调用 bonus_user_decision 请用户在聊天中亲自确认，也可在网页处理。"
        if state != "OK":
            notice = pending_launch_notice(result["budget"], external=result["controller"] == "external")
            if notice:
                result.update(launch_blocked=True, launch_notice=notice)
                next_action = (next_action + "可先保存答复。" if state == "NEEDS_CONFIRMATION" else "") + notice
        return dict(result, status=state, next_action=next_action)

    def status(self, cid):
        with self.service.gate(cid):
            return self._status(cid, self._access(cid))

    def operate(self, cid, operation, version="", **params):
        with self.service.gate(cid):
            meta = self._access(cid)
            user = self.actor()["display"]
            if operation == "stop":
                if not params.get("run_id"):
                    raise ValueError("请提供正在运行的任务编号。")
                return dict(stopping=self.service.stop(cid, user, params["run_id"]))
            self.service.idle(cid)
            # Result operations verify the complete group inside the case lock.
            # Never read a large detail file first for status and then for use.
            delivery_view = {"result": "amounts", "trace": "details", "export": "check"}.get(operation)
            if operation == "result" and params.get("view") in ("people","individuals","pending","rows"):
                delivery_view = "recipients"
            status = self._status(cid, meta, check_delivery=delivery_view is None)
            if version and version != status["version"]:
                raise ValueError("任务或材料已变化，请重新查询状态后再操作。")
            requires_version = operation in {
                "start",
                "resume",
                "attach",
                "finalize",
                "revision",
                "answer",
                "trace",
                "export",
                "validate",
            } or (operation == "result" and params.get("offset", 0) != 0)
            if requires_version and not version:
                raise ValueError("请提供查询进度时返回的当前版本。")
            d, obj, last = self._context(cid)
            out = d / "out"
            if operation in ("start", "resume"):
                requested = params.get("recheck_id")
                check = status.get("recheck")
                if requested and (operation != "resume" or check != {"kind": "program_update", "id": requested}):
                    raise ValueError("程序或本案核验条件已变化，请重新查询进度。本次未启动。")
                if check and not requested:
                    # Older callers explicitly resume using only the case version.
                    # Keep that path for a sealed, never-approved preview only.
                    fixed = cr.state_of(obj) or {}
                    if (operation != "resume" or check.get("kind") != "program_update"
                            or fixed.get("status") != "AWAITING_TOTAL_CONFIRMATION"
                            or fixed.get("approval") or fixed.get("prior_approved_basis")
                            or obj.get("total_confirmations")):
                        raise ValueError("本案已有确认记录。请查询最新进度，将 recheck.id 作为 recheck_id 一并提交。本次未启动。")
                if (status["status"] == "NEEDS_RECHECK" and not check and last.get("model") == "mcp-author"
                        and (cr.state_of(obj) or {}).get("status") == "APPROVED"):
                    # A bare resume must not carry an unverified approval into
                    # personnel calculations after a rejected recheck.
                    raise ValueError(status["next_action"])
                allowed = (
                    {"READY"}
                    if operation == "start"
                    else {
                        "INTERRUPTED",
                        "FAILED",
                        "AWAITING_REVIEW",
                        "REVISION_PENDING",
                        "NEEDS_RECHECK",
                        "READY_TO_RESUME",
                        "APPROVED",
                        "STOPPED",
                    }
                )
                if status["status"] not in allowed or status.get("pending"):
                    raise ValueError(status["next_action"])
                if notice := pending_launch_notice(status["budget"], external=status["controller"] == "external"):
                    raise ValueError(notice)
                if status["budget"].get("combined", {}).get("remaining") == 0:
                    raise ValueError("编制和核算服务合计可用额度已用完，请先核对本案用量。")
                if status["budget"].get("remaining") == 0:
                    if status["budget"].get("scope") == "server_only":
                        raise ValueError("核算服务额度不足，未启动新任务。请核对实际用量和预留。" + EXTERNAL_BUDGET_NOTE)
                    raise ValueError("案卷累计额度不足，未启动新任务。请核对实际用量和未确认的预留。")
                job = self.service.start(cid, user, expected=version)
                receipt = dict(case_id=cid, run_id=job.run_id, accepted=True, web_url=status["web_url"])
                if status.get("agent_dispatch"):
                    receipt.update(
                        agent_dispatch=True, next_action="已启用常驻 Agent。聊天端只查进度，不要重复编制或启动。"
                    )
                return receipt
            if operation == "attach":
                if status["status"] not in {
                    "NEEDS_MATERIALS",
                    "NEEDS_MATERIAL_CONFIRMATION",
                    "READY",
                    "NEEDS_SETTINGS",
                    "NEEDS_MATERIAL_REVIEW",
                }:
                    raise ValueError("已有任务，请在网页补正材料。")
                name = params["name"]
                if (
                    name != safe_name(name)
                    or len(name) > 160
                    or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
                    or re.match(r"(?i)^(?:CON|PRN|AUX|NUL|COM\d|LPT\d)\s*\.", name)
                ):
                    raise ValueError("仅接收普通文件名。")
                try:
                    data = base64.b64decode(params["content_base64"], validate=True)
                except (ValueError, binascii.Error):
                    raise ValueError("文件编码无效，请在网页上传原件。") from None
                if not 0 < len(data) <= 4 * 1024**2:
                    raise ValueError("请在网页上传大文件或核对空文件。")
                self.service.upload(cid, user, "materials", [(name, data)], add_only=True)
                return self.status(cid)
            if operation == "inspect":
                return dict(files=material_inventory(d), **status)
            if operation == "finalize":
                self.service.finalize_materials(
                    cid, user, version, expected_files=params["expected_files"]
                )
                return self.status(cid)
            if operation == "validate":
                rev = cr.active(cr.load(out)) or {}
                if not rev.get("id") or rev["id"] != params["revision_id"]:
                    raise ValueError("请使用当前修订编号。")
                verified = False
                if status["status"] == "OK" and rev.get("status") == "OK":
                    with cs.case_lock(out):
                        _, rnd, _ = cs._checked_round(out)
                        verified = (
                            rnd.get("revision_id") == rev["id"]
                            and self.service.version(cid) == status["version"]
                        )
                return dict(
                    verified=verified,
                    revision_id=rev["id"],
                    revision_status=rev["status"],
                    affected=rev.get("affected", []),
                    **status,
                )
            if operation == "revision":
                if (
                    status["status"] != "FAILED"
                    or "unsaved_error" in status
                    or last.get("status") != "FAILED"
                    or not cr.state_of(obj)
                ):
                    raise ValueError(
                        "仅可反馈已失败的计算。已完成或等待确认的任务需要用户在网页登记修订。"
                    )
                with cs.case_lock(out):
                    if version != self.service.version(cid):
                        raise ValueError("修订依据已变化，请重新查询。")
                    revision = cr.submit_locked(
                        out,
                        cs.load_case(out),
                        by=user,
                        kind="discrepancy",
                        description="技术排查建议，不能作为业务口径或审批依据。"
                        + _message(params["reason"], 1600),
                        evidence=_message(params["evidence"], 1600),
                        stage=params["stage"],
                    )
                self.store.audit(cid, user, "登记技术复核", revision=revision["id"])
                return dict(
                    revision_id=revision["id"], affected=revision["affected"], **self.status(cid)
                )
            if operation == "questions":
                fields = ("id", "text", "options", "details")
                return dict(
                    questions=(
                        [
                            {**{k: q[k] for k in fields if k in q}, **_question_details(q)}
                            for q in _waiting(out, obj, meta)
                        ]
                        if status["status"] == "NEEDS_CONFIRMATION"
                        else []
                    ),
                    **status,
                )
            if operation == "answer":
                with cs.case_lock(out):
                    if status["status"] != "NEEDS_CONFIRMATION" or version != self.service.version(cid):
                        raise ValueError("没有与当前版本匹配的待答问题。")
                    q = next(
                        (q for q in _waiting(out, obj, meta) if q["id"] == params["question_id"]), None
                    )
                    if not q:
                        raise ValueError("该问题已处理或不属于本案。")
                    message = _message(params["suggestion"], 1600)
                    suggestion = dict(version=version, question_id=q["id"], text=message)
                    write_text(d / "agent_suggestion.json", json.dumps(suggestion, ensure_ascii=False))
                    self.store.audit(cid, user, "提交答复建议，等待用户选择", question=q["id"])
                return dict(status="USER_REVIEW_REQUIRED", web_url=status["web_url"] + "#questions")
            if operation == "diagnose":
                if status["status"] == "STOPPED":
                    return dict(error="", failure={}, quality=(cr.state_of(obj) or {}).get("source_quality", {}), **status)
                if "unsaved_error" in status:
                    return dict(
                        error=status["unsaved_error"],
                        failure={"code": "round_not_saved", "advice": status["next_action"]},
                        quality={},
                        **status,
                    )
                fixed = cr.state_of(obj) or {}
                from bonus_agent.web import current_failure_context

                failure = current_failure_context(
                    last, fixed, dispatch=self.agent_dispatch and meta.get("controller") == "external"
                ) or {}
                job = self.service.runner.jobs.get(cid)
                error = last.get("error") or (job.message if job and job.status == "failed" else "")
                return dict(
                    failure={
                        k: failure[k]
                        for k in (
                            "summary",
                            "cause",
                            "owner",
                            "stage",
                            "message",
                            "advice",
                            "diagnosis",
                            "repair_advice",
                            "code",
                        )
                        if k in failure
                    },
                    error=str(error)[:1600],
                    quality=fixed.get("source_quality", {}),
                    **status,
                )
            if operation in ("rules", "formula"):
                state = cr.state_of(obj) or {}
                parts = state.get("adaptive_basis_contract", {}).get("parts", {})
                if operation == "rules":
                    return dict(
                        active_rules=state.get("active_rules", []),
                        sections=list(parts),
                        nodes=list(state.get("specs", {})),
                        **status,
                    )
                section = params["section"]
                if section not in parts and section not in state.get("specs", {}):
                    raise ValueError("请先查询本案实际存在的规则或公式节点。")
                data = parts[section] if section in parts else state["specs"][section]
                encoded = json.dumps(_clean(data), ensure_ascii=False, default=str)
                offset = params["offset"]
                if offset < 0 or offset > len(encoded):
                    raise ValueError("片段起点超出范围。")
                return dict(
                    section=section,
                    json_fragment=encoded[offset : offset + 6000],
                    next_offset=offset + 6000 if offset + 6000 < len(encoded) else None,
                    **status,
                )
            if status["status"] != "OK":
                raise ValueError("本版尚无可交付结果。" + status["next_action"])
            if delivery_view is None:
                raise ValueError("未识别的核算操作。")
            with cs.case_lock(out):
                try:
                    rnd, outputs, data = cs.read_verified_delivery(out, delivery_view)
                except cs.DeliveryError as exc:
                    raise ValueError(f"核算已完成，交付文件暂不可用。{exc}请查询案卷状态查看详情。") from None
                if self.service.version(cid) != status["version"]:
                    raise ValueError("核算结果已更新，请重新查看。")
                status["delivery"] = {"status": "READABLE"}
                return self._result(operation, params, status, data, rnd, outputs)

    def compare_inputs(self, cid, version, previous_id, previous_version):
        """Check both grants before reading either inventory. No cross-case writes."""
        from contextlib import ExitStack

        if not previous_id or not previous_version or not version:
            raise ValueError("比较材料需要指定对照案卷，并提供两个案卷的当前版本。")
        if previous_id == cid:
            raise ValueError("请指定两个不同的案卷进行材料比较。")
        ids = sorted((cid, previous_id))
        pinned = {cid: version, previous_id: previous_version}
        with ExitStack() as locks:
            for key in ids:
                self._access(key)
                locks.enter_context(self.service.gate(key))
            for key in ids:
                self.service.idle(key)
                locks.enter_context(cs.case_lock(self.store.dir(key) / "out"))
            meta = {key: self._access(key) for key in ids}
            files = {}
            for key in ids:
                if self.service.version(key) != pinned[key]:
                    raise ValueError("案卷版本已变化，请重新查询两个案卷的状态后再比较。")
                directory = self.store.dir(key)
                roles = material_role_report(directory)
                if roles["reports"] or roles["stale"] or roles["errors"]:
                    raise ValueError("材料用途尚未核实或已发生变化，请先在网页核对输入材料和参考答案。")
                files[key] = material_inventory(directory)
            for key in ids:
                self._access(key)
                if self.service.version(key) != pinned[key]:
                    raise ValueError("比较期间案卷版本发生变化，请查最新状态后重试。")
            scope = ("scenario", "organization_scope", "award_target", "period")
            differences = [k for k in scope if meta[cid].get(k) != meta[previous_id].get(k)]
            return dict(
                case_id=cid, version=version, previous_case_id=previous_id,
                previous_version=previous_version, different_scope_fields=differences,
                comparison=compare_input_lists(files[previous_id], files[cid]),
                note="只比对参与核算的原件内容。对照案有而本案未见的文件请核对本批是否适用。"
                     "同内容多份不按名字猜对应关系。未核实材料齐全，未复制规则、答复或审批，未启动计算。",
            )

    def compare(self, left, left_version, right, right_version):
        # Independent, version-pinned reads. Never use local reference files as model input.
        from decimal import Decimal, localcontext

        if not left_version or not right_version:
            raise ValueError("请先查询两个案卷的版本，再比较本次选定的结果。")
        a, b = [
            self.operate(cid, "result", v, view="summary")
            for cid, v in [(left, left_version), (right, right_version)]
        ]
        if (a["scenario"], a["award"], a["summary_only"], a["organization"]) != (
            b["scenario"],
            b["award"],
            b["summary_only"],
            b["organization"],
        ):
            raise ValueError("所属组织、奖项或核算范围不一致，请分别核对。")
        difference = {}
        with localcontext() as ctx:
            ctx.prec = 80
            for key in sorted(set(a["totals"]) | set(b["totals"])):
                x, y = a["totals"].get(key), b["totals"].get(key)
                difference[key] = dict(
                    before=x,
                    after=y,
                    change=(
                        str(Decimal(str(y)) - Decimal(str(x)))
                        if x is not None and y is not None
                        else None
                    ),
                )
        return dict(
            before_period=a["period"],
            after_period=b["period"],
            differences=NamedValues(difference),
            note="仅比较同名汇总项。期间可能重叠，不能相加，也不代表逐笔验收。",
        )

    def _result(self, operation, params, status, data, rnd, outputs):
        if operation == "export":
            if "excel" not in outputs or outputs["excel"][0] != "result.xlsx":
                raise ValueError("本版缺少已验证的 Excel 文件。")
            return dict(
                download_url=f"{status['web_url']}/exports/{status['version']}/{outputs['excel'][1]}/result.xlsx",
                sha256=outputs["excel"][1],
                requires_web_login=True,
                **status,
            )
        basis, settlement = data["basis"], data["settlement"]
        if operation == "trace":
            key = params["project"]
            if key not in basis["projects"]:
                raise ValueError("请使用本版项目清单中的准确编号。")
            project = basis["projects"][key]
            metric = params.get("metric")
            if metric:
                traces = project.get("traces", {})
                if metric not in traces:
                    raise ValueError("该项目没有这个指标的独立追溯记录。")
                pool = basis.get("trace_pool", {})
                return dict(
                    key=key,
                    metric=metric,
                    value=project["metrics"].get(metric),
                    evidence=[
                        pool.get(x.get("id"), x) if isinstance(x, dict) else x for x in traces[metric]
                    ],
                    **status,
                )
            public = dict(project)
            for key in ("metrics", "traces"):
                if isinstance(public.get(key), dict):
                    public[key] = NamedValues(public[key])
            return dict(project=public, **status)
        if operation == "result":
            view = params["view"]
            people, pending = cs.split_recipients(settlement)
            counts = dict(people_count=len(people), pending_category_count=len(pending),
                          recipient_count=len(people) + len(pending))
            if view == "summary":
                return dict(
                    totals=NamedValues(basis["totals"]),
                    pool=basis["pool"],
                    projects=len(basis["projects"]),
                    summary_only=settlement.get("summary_only", False),
                    settlement={
                        k: settlement[k]
                        for k in ("allocated", "pending", "residual", "components")
                        if k in settlement
                    },
                    **counts,
                    confirmed=bool(rnd.get("confirmed")),
                    **status,
                )
            if view == "projects":
                rows = [dict(key=k, amount=x.get("alloc")) for k, x in basis["projects"].items()]
            elif view in ("individuals", "pending", "people"):
                # Keep legacy mixed rows and offsets intact for existing clients.
                rows = {"individuals": people, "pending": pending, "people": settlement["people"]}[view]
                info = {"scope_note": "此视图包含所有去向。查询个人金额用 individuals，待分配用 pending。"} if view == "people" else {}
                return dict(view=view, **_page(rows, params["offset"], params["limit"]), **counts, **info, **status)
            elif view == "rows":
                rows = settlement["rows"]
            else:
                raise ValueError("请选择汇总、项目、实名人员、待分配、全部去向或角色明细。")
            return dict(view=view, **_page(rows, params["offset"], params["limit"]), **status)
        raise ValueError("本案不支持这项操作。")
