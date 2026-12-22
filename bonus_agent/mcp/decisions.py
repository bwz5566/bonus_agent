"""Optional trusted human interaction channel, separate from the model's MCP tools."""

import hmac
import json
import re
import time

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from bonus_agent import case as cs, commission_revision as cr
from bonus_agent.agent_cases import _waiting, _question_details
from bonus_agent.recovery import fingerprint


def _current(cases, cid, meta, roles):
    from bonus_agent.web import (
        pending_basis_confirmations,
        _display_checkpoint,
        _newer_progress,
        _team_only,
    )

    status = cases._status(cid, meta)
    directory, obj, last = cases._context(cid)
    out = directory / "out"
    if _newer_progress(_display_checkpoint(out), obj, cr.active_id(cr.load(out))):
        raise ValueError("本案已有更新的计算，请先查看当前进度。")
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


def decide(cases, data):
    from bonus_agent.web import _save_form_answers

    cid = data.get("case_id")
    if not isinstance(cid, str) or not re.fullmatch("[0-9a-f]{12}", cid):
        raise PermissionError
    with cases.service.gate(cid):
        meta = cases._access(cid)
        cases.service.idle(cid)
        roles = cases.store.users.load().get(cases.account, {}).get("roles", [])
        if "editor" not in roles:
            raise PermissionError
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
            card = _current(cases, cid, meta, roles)
            if data.get("action") == "preview":
                # The signed response covers the advice, but a model edit cannot
                # change a human decision receipt or supply an answer at commit.
                if card["kind"] == "answer" and cases.can_share(meta, cases.actor()):
                    if suggestion := question_suggestion(out.parent, card["version"], {card["question_id"]}):
                        card["agent_suggestion"] = suggestion[1]
                return card
            if data.get("action") != "commit" or data.get("receipt") != card["receipt"]:
                raise ValueError("材料、问题或金额版本已变化，请重新核对。")
            if card["kind"] == "total" and card.get("launch_notice"):
                raise ValueError(card["launch_notice"])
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
                cases.store.audit(cid, user, "答复问题", question=qid, answer=answer)
                if card["remaining"]:
                    return dict(
                        case_id=cid, status="NEEDS_CONFIRMATION", saved=True, pending=card["remaining"]
                    )
                if card.get("launch_notice"):
                    return dict(case_id=cid, status="READY_TO_RESUME", saved=True, launch_blocked=True,
                                message="答复已保存。" + card["launch_notice"])
        if card["kind"] == "total":
            job = cases.service.runner.start_confirmation(cid, user, card["scheme"], card["digest"])
        else:
            job = cases.service.start(cid, user)
        return dict(
            case_id=cid,
            status="RUNNING",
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
            result = await run_in_threadpool(decide, cases, data)
        except PermissionError:
            return JSONResponse({}, 403)
        except (cs.CaseBusyError, cs.ConfirmError, ValueError, RuntimeError):
            return JSONResponse({"error": "请重新查询案卷状态，核对权限、选项和版本。"}, 409)
        response = JSONResponse(result)
        response.headers["x-bonus-signature"] = hmac.digest(
            secret.encode(), b"response:" + signature.encode() + b":" + response.body, "sha256"
        ).hex()
        return response
