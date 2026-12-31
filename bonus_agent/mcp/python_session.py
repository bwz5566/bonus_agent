"""Session-level boundaries shared by the CLI and web adapters. No model or tool IO."""

from contextlib import contextmanager
import os
import re

from ..calculation_session import SessionStop


@contextmanager
def exclusive_case(root):
    """Release the OS lock even after an exception or a crashed worker."""
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / ".session.lock"
    if path.is_symlink():
        raise SessionStop("案卷锁文件路径异常。")
    with path.open("a+b") as f:
        try:
            if os.name == "nt":
                import msvcrt

                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise SessionStop("该案卷正在处理或未能取得写锁。未重复启动或扣费。") from exc
        yield


def bind_models(host, state, args, *, new=False):
    author = state["requested_model"]
    saved = state.get("review_model", author)
    chosen = getattr(args, "review_model", None) or saved
    if author != args.model or (not new and saved != chosen):
        raise SessionStop("本案执行或复核模型已绑定，不能在续算时切换。")
    if not chosen.strip() or host.provider_for(author) != host.provider_for(chosen):
        raise SessionStop("复核模型须与编制模型属于同一服务商，未向其他接口发送材料。")
    state["review_model"] = chosen


def current_model(state):
    author = state["requested_model"]
    return (
        state.get("review_model", author)
        if state.get("preview") and not state.get("revision_request")
        else author
    )


def retire(state):
    # Preserve the immutable notebook (and audit trail), drop out-of-date conclusions.
    for k in (
        "preview",
        "review_workspace",
        "excel_sample",
        "repair_step",
        "stop_reason",
        "review_scripts",
        "recheck",
        "last_advance",
        "review_return",
        "revision_request",
        "budget_stop",
        "review_attempt",
        "lookups",
        "last_issue",
    ):
        state.pop(k, None)
    state.update(
        status="ready",
        idle=0,
        notes={},
        outcomes={},
        context_start=len(state["steps"]),
        next_goal="用户口径已变。按最新答复检查已有单元并重算相关指标，重新提交预览。",
    )


def amend(state, topic, answer, version, decision_id):
    if (
        state.get("verified")
        or state.get("pending")
        or "paid_turn" in state
        or not topic
        or topic not in state["known"]
        or version != decision_id(state)
        or not isinstance(answer, str)
        or not 0 < len(answer.strip()) <= 4000
    ):
        raise SessionStop("只能修正当前未交付版本已采用的答复。核对主题、答复指纹和未处理的问题。")
    old = state["known"][topic]
    if old["answer"] == answer.strip():
        raise SessionStop("答复无变化，无需重算。")
    state.setdefault("revisions", []).append(
        dict(
            previous=old,
            topic=topic,
            decision_id=version,
            preview=(state.get("preview") or {}).get("preview_id"),
            notebook_id=state.get("notebook_id"),
            step=len(state["steps"]),
        )
    )
    state["bank"][topic] = state["known"][topic] = dict(old, answer=answer.strip())
    retire(state)


def amend_reply(state, index, answer, version, decision_id):
    """Keep the original messages for audit but point active evidence to the replacement."""
    discussions = state.get("discussions", [])
    if (
        state.get("verified")
        or state.get("pending")
        or "paid_turn" in state
        or not str(index).isascii()
        or not str(index).isdecimal()
        or len(str(index)) > 8
        or not 1 <= int(index) <= len(discussions)
        or version != decision_id(state)
        or not isinstance(answer, str)
        or not 0 < len(answer.strip()) <= 6000
    ):
        raise SessionStop("只能修订当前未交付案卷已答复的问题，请先核对答复版本。")
    discussion = discussions[int(index) - 1]
    at = discussion.get("reply_at")
    if at is None or discussion["revision"] != state["inputs"]["revision"]:
        raise SessionStop("该答复不属于当前原件。")
    history = state["history"]
    if history[at].get("role") != "user" or history[at]["content"].strip() == answer.strip():
        raise SessionStop("未找到有效的答复变更。")
    state.setdefault("revisions", []).append(
        dict(
            previous_reply=at,
            discussion=int(index),
            decision_id=version,
            preview=(state.get("preview") or {}).get("preview_id"),
            notebook_id=state.get("notebook_id"),
            step=len(state["steps"]),
        )
    )
    discussion["reply_at"] = len(history)
    history.append(dict(type="message", role="user", content=answer.strip()))
    retire(state)


def failure_memory(state):
    """Summarize repeated failures only in the active scope, without old code."""
    if not state.get("repair_step"):
        return []
    begin = state.get("context_start", 0)
    section = (state.get("preview") or {}).get("next_section")
    counts = {}
    entries = state["steps"][begin:]
    for step in reversed(entries[-12:]):
        f = step["feedback"]
        if f.get("status") in ("reviewed", "verified", "saved", "preview"):
            break
        if f.get("status") != "invalid" or f.get("section") != section:
            continue
        m = re.findall(r"\b\w+(?:Error|Exception)\b", str(f.get("error", "")))
        reason = m[-1] if m else ("金额差异" if f.get("differences") else "校验未通过")
        k = (step.get("cell"), reason)
        counts[k] = counts.get(k, 0) + 1
    return [{"位置": k[0], "类型": k[1], "次数": n} for k, n in counts.items()][:5]
