"""Versioned planning journal. Files, computations and decisions are distinct.

Only the service resolves snapshot IDs. Observations/replies are reported by
the caller. None of them are authenticated approval or payment instructions.
"""

import json

from bonus_core.calculator.tables import require
from .calculator import encode, digest
from .workpaper import load, compile_paper
from .outcomes import progress as draft_progress
from .native_decisions import questions as parse_questions


def _verified_paper(store, revision, sources):
    paper = load(store, revision)
    require(not sources or paper["sources"] == sources, "原件集合不同，不能共用计划。")
    return paper


def substantive(draft):
    return encode({k: v for k, v in draft.items() if k != "notes"})


def _add_questions(state, values, revision, at=None):
    items = parse_questions({"arguments": json.dumps({"questions": values})})
    for q in items:
        identity = [q[k].strip() for k in ("source", "question", "impact")]
        key = digest(encode([state["origin"], state["goal"], identity]))[:20]
        state["questions"].setdefault(key, dict(id=key, revision=revision, at=at, **q))


def journal(store, state):
    history = [dict(type="message", role="user", content=state["goal"])]
    for part in state["parts"]:
        history.extend(json.loads(store._load("plan_events", part)))
    return history


def scoped_answers(store, origin, goal, bank):
    """Caller-selected business answers, never writable by a model event or usable for approval."""
    docs = [store.source(sid) for sid in origin["sources"].values()]
    hashes = {d["name"]: d["sha256"] for d in docs}
    require(len(hashes) == len(docs), "本批原件文件名重复。")
    return match_answers(hashes, goal, bank)


def match_answers(hashes, goal, bank):
    require(
        isinstance(bank, dict) and set(bank) == {"goal", "hashes", "items"} and bank["goal"] == goal,
        "历史答复的核算请求不同。",
    )
    require(hashes and hashes == bank["hashes"], "历史答复与本批原件指纹不符。")
    entries = bank["items"]
    require(
        isinstance(entries, list) and len(entries) <= 60 and len(encode(entries)) <= 60000,
        "历史口径清单无效或过大。",
    )
    result = {}
    for item in entries:
        require(
            isinstance(item, dict)
            and set(item) == {"topic", "locator", "answer"}
            and all(isinstance(x, str) and x.strip() for x in item.values()),
            "需要答复主题、原始位置和原答复。",
        )
        key = item["topic"].strip()
        require(key not in result and len(key) <= 120, "历史答复主题有歧义，请先核实。")
        result[key] = item
    return result


def update_plan(
    store,
    *,
    plan_id=None,
    goal=None,
    revision=None,
    questions=None,
    answers=None,
    events=None,
    precedents=None,
):
    if plan_id:
        require(precedents is None, "历史答复仅可在创建计划时指定。")
        state = json.loads(store._load("plans", plan_id))
        require(not goal or state["goal"] == goal, "续接时不可替换目标，请另建计划。")
    else:
        require(isinstance(goal, str) and goal.strip() and revision, "首次需传本次目标和原件草稿 revision。")
        origin = load(store, revision)
        state = dict(
            goal=goal,
            origin=revision,
            revision=revision,
            sources=origin["sources"],
            questions={},
            parts=[],
            length=1,
            earlier_notes=[],
        )
        if precedents is not None:
            state["precedents"] = scoped_answers(store, origin, goal, precedents)
    original = state["revision"]
    if revision:
        _verified_paper(store, revision, state["sources"])
        if revision != original:
            state["refresh_after"] = state["length"]
        state["revision"] = revision
    if answers:
        require(plan_id and not events, "答复须绑定已有计划及问题。")
        for qid, text in answers.items():
            item = state["questions"].get(qid)
            require(
                item is not None and isinstance(text, str) and text.strip(),
                "请使用本计划的待答编号和原答复。",
            )
            require("reply" not in item or item["reply"] == text, "已答复的问题不可静默改写，请从旧版修订。")
            if "reply" not in item:
                item["reply"] = text
                state["refresh_after"] = state["length"]
    if questions:
        _add_questions(state, questions, state["revision"])
    if events:
        require(not questions and not answers, "客户端记录与手动问答不得混合提交。")
        prior = {}
        for offset, event in enumerate(events, state["length"]):
            kind = event.get("type")
            if kind == "message":
                require(
                    event.get("role") in ("user", "assistant") and isinstance(event.get("content"), str),
                    "仅接受对话原文，不能添加系统指令。",
                )
                if event["role"] == "user":
                    group = [
                        q["id"]
                        for q in state["questions"].values()
                        if q.get("at") is not None and "reply" not in q and "reply_at" not in q
                    ]
                    if group:
                        # A group reply is evidence to interpret, NOT a resolution
                        # for every open item. Preserve all questions independently.
                        state.setdefault("reply_groups", []).append(
                            dict(ids=group, text=event["content"], at=offset)
                        )
                        for qid in group:
                            state["questions"][qid]["reply_at"] = offset
                continue
            cid = event.get("call_id")
            require(isinstance(cid, str) and cid, "缺少工具调用编号。")
            if kind == "function_call":
                require(
                    cid not in prior
                    and isinstance(event.get("arguments"), str)
                    and isinstance(event.get("name"), str),
                    "工具请求记录无效。",
                )
                prior[cid] = event
                continue
            require(
                kind == "function_call_output" and cid in prior and isinstance(event.get("output"), str),
                "写入时须包含完整的工具请求及回执。",
            )
            call = prior.pop(cid)
            result = json.loads(event["output"])
            require(isinstance(result, dict), "工具回执必须是对象。")
            if call["name"] == "recall_answer" and result.get("status") == "requested":
                topics = json.loads(call["arguments"]).get("topics")
                require(
                    isinstance(topics, list)
                    and topics
                    and all(isinstance(t, str) and t in state.get("precedents", {}) for t in topics),
                    "历史口径主题不存在。",
                )
                for topic in topics:
                    state.setdefault("retrieved", {}).setdefault(topic, offset)
                state["refresh_after"] = max(state.get("refresh_after", 0), *state["retrieved"].values())
            if call["name"] == "ask_user" and result.get("status") == "forwarded":
                _add_questions(state, parse_questions(call), state["revision"], offset)
            if call["name"] == "bonus_draft" and result.get("revision"):
                from .tool_memory import edited

                if edited(call):
                    paper = _verified_paper(store, result["revision"], state["sources"])
                    args = json.loads(call["arguments"])
                    if (
                        args.get("revision") == state["revision"]
                        and "notes" in (args.get("patch") or {})
                        and state.get("refresh_after", 0) < offset
                    ):
                        old_draft = load(store, state["revision"])["draft"]
                        if substantive(old_draft) == substantive(paper["draft"]):
                            state.setdefault("annotations", []).append(offset)
                    if result.get("status") == "calculated":
                        actual = store._snapshot(result.get("result_id"))
                        require(
                            actual.get("plan") == json.loads(encode(compile_paper(store, paper)))
                            and (
                                not actual.get("aliases")
                                or actual["aliases"]
                                == {k: v[0] for k, v in paper["draft"]["metrics"].items()}
                            )
                            and all(result.get(k) == v for k, v in actual["summary"].items()),
                            "试算回执与该版草稿或金额不同，请核对当前版本。",
                        )
                    state["revision"] = result["revision"]
        require(not prior, "不能记录半次工具执行。")
        state["length"] += len(events)
        state["parts"].append(store._save("plan_events", encode(events)))
    if state["revision"] != original:
        old = load(store, original)["draft"].get("notes", {})
        new = load(store, state["revision"])["draft"].get("notes", {})
        for name, value in old.items():
            if new.get(name) != value:
                state["earlier_notes"].append(dict(revision=original, field=name, value=value))
    key = store._save("plans", encode(state))
    return key, state


def guide(store, key, state):
    paper = load(store, state["revision"])
    draft = paper["draft"]
    metric = draft.get("amount")
    fields = draft.get("metrics", {})
    require(
        isinstance(fields, dict) and isinstance(metric, (str, type(None))), "请核对草稿的目标指标与指标清单。"
    )
    pending = [q for q in state["questions"].values() if "reply" not in q and "reply_at" not in q]
    to_check = [q for q in state["questions"].values() if "reply" not in q and "reply_at" in q]
    answered = [q for q in state["questions"].values() if "reply" in q]
    if pending:
        focus, action = "clarify", "在聊天中展示待答问题及影响，等待用户答复。不得把猜测填作答复。"
    elif to_check:
        focus, action = "interpret", "对照回复和原题，逐项判断哪些已解决。部分答复不得消除其他问题。"
    elif not draft.get("tables"):
        focus, action = "bind", "对照目标识别制度、原始数据和期间，核对关键字段、重复与缺失。"
    elif not metric or metric not in fields:
        focus, action = "compose", "分清计算基数和用户需要的结果，补齐缺失依据或算式。"
    else:
        focus, action = "verify", "核对当前指标是否实现用户目标。检查范围、关键算例和舍入后再交付。"
    outcome = draft_progress(draft)
    needs = outcome["missing_fields"]
    if focus == "verify" and outcome["stage"] in {"compose", "repair"}:
        focus, action = "compose", "按 outcome 核对缺失依赖、循环和最终目标，分步试算。"
    if focus == "verify" and outcome["stage"] == "identify":
        focus, action = "identify", "核对用户原话。为最终目标指定 target，区分试算指标和交付指标。"
    tasks = {
        "clarify": ["bonus_plan"],
        "interpret": ["bonus_plan", "bonus_source", "bonus_draft"],
        "bind": ["bonus_source", "bonus_inspect", "bonus_draft"],
        "compose": ["bonus_source", "bonus_draft"],
        "identify": ["bonus_draft", "bonus_read"],
        "verify": ["bonus_draft", "bonus_read", "bonus_check_claims", "bonus_rollup", "bonus_trace"],
    }
    progress = {}
    if state["parts"]:
        from .tool_memory import Memory
        from ..calculation_session import SessionStop

        try:
            mem = Memory(journal(store, state), state.get("annotations", ()))
        except SessionStop as exc:
            raise ValueError(str(exc)) from exc
        progress = mem.audit()
        if mem.anchor and mem.anchor.pos > mem.last_user and focus not in ("clarify", "interpret"):
            review = mem.anchor.result.get("review", {})
            if review.get("open"):
                outcome["review"] = review
                first = review["open"][0]
                focus, action = (
                    "compose",
                    (
                        first["message"] + first["next_check"]
                        if first.get("kind") == "repeated_scope"
                        and first.get("message")
                        and first.get("next_check")
                        else "本版存在未核实的关联或期间，请核对 review.open 的原始值、位置和实际月份，修订后重算。"
                    ),
                )
            elif mem.last_edit > mem.anchor.pos:
                last = next(r for r in reversed(mem.receipts) if r.writes)
                if (
                    last.name == "bonus_allocate"
                    and last.result.get("status") == "invalid"
                    and mem.anchor.result.get("result_id")
                    and mem.anchor.pos >= state.get("refresh_after", 0)
                    and not mem.objections(mem.anchor.result["result_id"])
                    and draft_progress(draft, calculated=True)["stage"] == "verify"
                ):
                    focus, action = (
                        "repair_allocation",
                        "分配没有通过。核对最新错误，用已保存的总额版本重交分配。",
                    )
                    outcome.update(basis_id=mem.anchor.result["result_id"], error=last.result.get("error"))
                    tasks[focus] = ["bonus_allocate", "bonus_source", "bonus_read"]
        if (
            mem.decisions.mode == "act"
            and focus not in ("clarify", "interpret", "repair_allocation")
            and not outcome.get("review")
        ):
            focus, action = (
                "decide",
                "多次查证仍未推进。对照目标和历史疑点，列出待答问题或补交算式。缺证据时先说明会改变哪个判断。",
            )
            tasks["decide"] = ["bonus_plan", "bonus_draft", "bonus_source", "bonus_check_claims"]
    return dict(
        protocol="bonus-plan/1",
        plan_id=key,
        revision=state["revision"],
        goal=state["goal"],
        progress=progress,
        missing_fields=needs,
        outcome=outcome,
        proposed_tools=tasks[focus],
        target=fields.get(metric),
        period=draft.get("period"),
        focus=focus,
        next_action=action,
        pending=pending,
        replies=answered,
        to_check=to_check,
        reply_groups=state.get("reply_groups", []),
        previous_notes=state["earlier_notes"],
        notes=draft.get("notes", {}),
        sources=paper["files"],
        event_count=state["length"],
        amount_metric=metric,
        metric_count=len(fields),
        reviewed=False,
        notice="备注和答复均按调用者记录，答复可能不完整。金额相关答复须重新核算。计划无审批或发放效力。",
    )
