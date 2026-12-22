"""Optional trusted human interaction channel, separate from the model's MCP tools."""

import hashlib
import hmac
import json
import re
import time

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from bonus_agent import case as cs, commission_revision as cr
from bonus_agent.agent_cases import _waiting, _question_details
from bonus_agent.infra.atomic import storage_denial
from bonus_agent.recovery import fingerprint


class _NotApplied(ValueError):
    """Only raise before writing an answer or requesting approval."""

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def _outcome(cases, cid, roles, ref):
    """Look up this exact signed POST. Later progress cannot prove who submitted it."""
    for entry in reversed(cases.store.audit_log(cid)):
        if entry.get("decision_ref") != ref or entry.get("user") != "Open WebUI · " + cases.account:
            continue
        if entry.get("action") == "答复问题":
            return dict(case_id=cid, request_effect="answer_saved",
                        message="已核实这次答复已保存。请查看最新进度，无需重复填写。")
        if entry.get("action") == "受理聊天总额确认":
            if "approver" not in roles:
                raise PermissionError
            result = dict(case_id=cid, request_effect="total_requested",
                          message="已核实服务受理了这次总额确认请求。是否复算通过请查看最新进度，不要重复提交。")
            run = entry.get("run_id")
            if run and cases.service.task(cid).get("run_id") == run:
                result["run_id"] = run
            return result
    return dict(case_id=cid, request_effect="unknown",
                message="暂未查到这次提交的回执，无法确定是否生效。请先查询最新进度，不要重复提交。")


def _current(cases, cid, meta, roles):
    from bonus_agent.web import (
        pending_basis_confirmations,
        _display_checkpoint,
        _newer_progress,
        _team_only,
    )

    status = cases._status(cid, meta, check_delivery=False)
    if status["status"] == "READY_TO_RESUME":
        raise _NotApplied("answers_received", "本轮答复已经保存，本次没有重复写入。请查看进度，明确要求继续后再续算。")
    if status["status"] in ("APPROVED", "OK"):
        raise _NotApplied("already_processed", "本版总额已处理，本次没有重复提交。请查看最新进度和结果。")
    if status["status"] == "STOPPED":
        raise _NotApplied("stopped", "本案已按要求停止。本次未提交，也没有重启核算。")
    if status["status"] == "NEEDS_RECHECK":
        if status.get("launch_blocked"):
            raise _NotApplied("launch_blocked", "本次未确认总额。" + status["next_action"])
        if status.get("recheck", {}).get("kind") == "program_update":
            if status.get("recheck_stage") == "after_confirmation":
                raise _NotApplied("program_update", status["next_action"] + "本次没有重复提交。")
            raise _NotApplied("program_update", "核算程序已升级，旧表不能直接确认。本次未确认总额。"
                              "请先要求继续核算，重新核验后再核对新表。重验可能使用本案模型额度。")
        raise _NotApplied("needs_recheck", "本次未提交。请先查询案卷进度，核对原件、计算依据和审批记录。")
    directory, obj, last = cases._context(cid)
    out = directory / "out"
    if _newer_progress(_display_checkpoint(out), obj, cr.active_id(cr.load(out))):
        raise _NotApplied("newer_progress", "本案已有更新的计算，本次未提交。请先查看当前进度。")
    card = dict(
        case_id=cid,
        name=meta["name"],
        period=meta.get("period"),
        version=status["version"],
        controller=status["controller"],
    )
    if status["status"] == last.get("status") == "NEEDS_CONFIRMATION" and status.get("pending"):
        pending = _waiting(out, obj, meta)
        q = pending[0]
        card.update(
            kind="answer",
            question_id=q["id"],
            text=q["text"],
            options=q.get("options") or [],
            remaining=len(pending) - 1,
            restricted=q.get("decision_type") == "source_quality",
            details=_question_details(q),
        )
    elif status["status"] == "AWAITING_TOTAL_CONFIRMATION":
        if "approver" not in roles:
            raise PermissionError
        items = list(pending_basis_confirmations(obj, out))
        if len(items) != 1:
            raise ValueError("没有唯一待核验总额，请查看案卷。")
        scheme, basis, digest = items[0]
        card.update(
            kind="total",
            scheme=scheme,
            digest=digest,
            pool=str(basis["pool"]),
            totals={k: str(v) for k, v in basis["totals"].items()},
            count=len(basis["objects"]),
            team_only=_team_only(cr.state_of(obj) or {}),
        )
    else:
        raise ValueError("没有待确认的业务问题或总额，请先查询最新进度。")
    if status.get("launch_blocked"):
        # Bind the action to its actual effect. A hold clearing while the user
        # is reading a save-only prompt must not authorize a paid launch.
        card["launch_notice"] = status["launch_notice"]
    card = json.loads(json.dumps(card, ensure_ascii=False, default=str))
    card["receipt"] = fingerprint(card)
    return card


def question_suggestion(directory, version, question_ids):
    """Optional display text only. Ignore malformed, unrelated and obsolete drafts."""
    path = directory / "agent_suggestion.json"
    try:
        if path.is_symlink() or not path.is_file():
            return None
        with path.open("rb") as stream:
            raw = stream.read(16385)
        if len(raw) > 16384:
            return None
        draft = json.loads(raw.decode("utf8"))
    except (OSError, ValueError, RecursionError):
        return None
    if (
        not isinstance(draft, dict)
        or set(draft) != {"version", "question_id", "text"}
        or draft["version"] != version
        or not isinstance(draft["question_id"], str)
        or draft["question_id"] not in question_ids
        or not isinstance(draft["text"], str)
        or not 1 <= len(draft["text"]) <= 1600
    ):
        return None
    # A suggestion must never start a new option line or override text direction.
    text = "".join(c if c.isprintable() else " " for c in draft["text"]).strip()
    return (draft["question_id"], text) if text else None


def decide(cases, data, request_id):
    from bonus_agent.web import _save_form_answers

    cid = data.get("case_id")
    if not isinstance(cid, str) or not re.fullmatch("[0-9a-f]{12}", cid):
        raise PermissionError
    with cases.service.gate(cid):
        meta = cases._access(cid)
        roles = cases.store.users.load().get(cases.account, {}).get("roles", [])
        if "editor" not in roles:
            raise PermissionError
        if data.get("action") == "outcome":
            original = data.get("request_id")
            if not isinstance(original, str) or not re.fullmatch("[a-f0-9]{64}", original):
                raise ValueError("无法识别提交编号。")
            return _outcome(cases, cid, roles, fingerprint([cid, data["user_id"], original]))
        if data.get("action") in ("preview", "commit") and cases.service.runner.running(cid):
            raise _NotApplied("running", "本案已经在处理。本次没有重复提交，请查看正在进行的任务。")
        cases.service.idle(cid)
        user = "Open WebUI · " + cases.account
        if data.get("action") in ("switch_preview", "switch_commit"):
            target = data.get("target")
            if target not in ("external", "internal") or target == meta.get("controller", "internal"):
                raise ValueError("无效或重复的切换。")
            card = dict(
                case_id=cid,
                name=meta["name"],
                period=meta.get("period"),
                target=target,
                agent_dispatch=bool(cases.agent_dispatch and target == "external"),
                version=cases.service.version(cid),
            )
            card["receipt"] = fingerprint(card)
            if data["action"] == "switch_preview":
                return card
            if card["receipt"] != data.get("receipt"):
                raise ValueError("进度已改变。")
            cases.handover(
                cid, dict(name=cases.account, display=user, roles=roles), card["version"], target
            )
            return dict(
                case_id=cid, controller=target, message="已切换编制方，未启动计算。请查询 bonus_status。"
            )
        out = cases.store.dir(cid) / "out"
        with cs.case_lock(out):
            if data.get("action") not in ("preview", "commit"):
                raise ValueError("未知确认操作。")
            card = _current(cases, cid, meta, roles)
            if data.get("action") == "preview":
                # The signed response covers the advice, but a model edit cannot
                # change a human decision receipt or supply an answer at commit.
                if card["kind"] == "answer" and cases.can_share(meta, cases.actor()):
                    if suggestion := question_suggestion(out.parent, card["version"], {card["question_id"]}):
                        card["agent_suggestion"] = suggestion[1]
                return card
            if card["kind"] == "total" and card.get("launch_notice"):
                raise _NotApplied("launch_blocked", "本次未确认总额。" + card["launch_notice"])
            if data.get("receipt") != card["receipt"]:
                raise _NotApplied("version_changed", "弹窗打开后，材料、问题、金额版本或运行条件已变化。"
                                  "本次未保存答复或确认总额。请重新查看本案，按最新内容核对。")
            ref = fingerprint([cid, data["user_id"], request_id])
            if card["kind"] == "answer":
                qid = card["question_id"]
                choice = data.get("choice")
                text = data.get("text", "")
                if not isinstance(text, str) or len(text) > 3000:
                    raise ValueError("请提供 3000 字以内的业务口径。")
                if choice is not None and (
                    type(choice) is not int or not 0 <= choice < len(card["options"])
                ):
                    raise ValueError("选项已变化，请重新核对。")
                form = {f"text_{qid}": text}
                if choice is not None:
                    form[f"ans_{qid}"] = str(choice)
                obj = cs.load_case(out)
                done, qs = _save_form_answers(out, cr.state_of(obj), form, user, roles)
                if done != [qid]:
                    raise ValueError("未收到有效答复。")
                answer = next(q["answer"] for q in qs if q["id"] == qid)
                cases.store.audit(cid, user, "答复问题", question=qid, answer=answer, decision_ref=ref)
                if card["remaining"]:
                    return dict(
                        case_id=cid, status="NEEDS_CONFIRMATION", saved=True, pending=card["remaining"]
                    )
                if card.get("launch_notice"):
                    return dict(case_id=cid, status="READY_TO_RESUME", saved=True, launch_blocked=True,
                                message="答复已保存。" + card["launch_notice"])
        if card["kind"] == "total":
            job = cases.service.runner.start_confirmation(cid, user, card["scheme"], card["digest"])
            cases.store.audit(cid, user, "受理聊天总额确认", run_id=job.run_id, decision_ref=ref)
        else:
            try:
                job = cases.service.start(cid, user)
            except (RuntimeError, ValueError, OSError):
                # The answer and audit event were committed before scheduling.
                # A missing job receipt is not proof that no worker started.
                return dict(case_id=cid, saved=True, request_effect="answer_saved",
                            message="答复已保存，但未拿到运行编号。请先查看本案进度。若没有继续运行，可要求续算，无需重复作答。")
        return dict(
            case_id=cid,
            status="RUNNING",
            request_effect="total_requested" if card["kind"] == "total" else "answer_saved",
            run_id=job.run_id,
            controller=card["controller"],
            message=(
                "已收到总额确认，正在后台复算，尚未交付。"
                if card["kind"] == "total"
                else "已保存答复，正在继续核算。"
            ),
        )


def install_decisions(app, cases, secret, user_id, mcp_token):
    if not secret and not user_id:
        return
    if (
        not user_id
        or not user_id.strip()
        or not secret
        or secret == mcp_token
        or not re.fullmatch(r"[!-~]{32,256}", secret)
    ):
        raise ValueError("聊天确认需要独立的 BONUS_DECISION_TOKEN 和绑定的 BONUS_OPENWEBUI_USER_ID。")
    cases.chat_decisions = True

    @app.post("/integrations/openwebui/decision")
    async def decision(request: Request):
        if request.headers.getlist("origin"):
            return JSONResponse({}, 403)
        body = bytearray()
        async for part in request.stream():
            if len(body) + len(part) > 32768:
                return JSONResponse({}, 413)
            body.extend(part)
        signature = hmac.digest(secret.encode(), b"request:" + body, "sha256").hex()
        if not hmac.compare_digest(
            signature.encode(), request.headers.get("x-bonus-signature", "").encode()
        ):
            return JSONResponse({}, 403)
        try:
            data = json.loads(body)
            if (
                not isinstance(data, dict)
                or data.get("user_id") != user_id
                or type(data.get("timestamp")) is not int
                or abs(time.time() - data["timestamp"]) > 90
            ):
                raise PermissionError
            result = await run_in_threadpool(decide, cases, data, hashlib.sha256(body).hexdigest())
            response = JSONResponse(result)
        except PermissionError as exc:
            if storage_denial(exc):
                # The failure could follow a write. The trusted client checks
                # this request's outcome instead of submitting the decision again.
                return JSONResponse({"error": "case_storage_unavailable"}, 503)
            return JSONResponse({}, 403)
        except _NotApplied as exc:
            response = JSONResponse(dict(case_id=data["case_id"], request_effect="not_applied",
                                         reason=exc.reason, message=str(exc)), 409)
        except (cs.CaseBusyError, cs.ConfirmError, ValueError, RuntimeError):
            return JSONResponse({"error": "请重新查询案卷状态，核对权限、选项和版本。"}, 409)
        response.headers["x-bonus-signature"] = hmac.digest(
            secret.encode(), b"response:" + signature.encode() + b":" + response.body, "sha256"
        ).hex()
        return response
