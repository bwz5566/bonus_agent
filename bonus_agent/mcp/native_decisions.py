"""Conversation decisions, separate from computation snapshots and source pagination.

The journal is replayable. A model observation or a tool return is never a user
answer. The only transition to a reply is the host receiving a new user message.
"""

import hashlib
import json
from collections import Counter

from ..calculation_session import strict_object


def fingerprint(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).digest()


READS = {"bonus_source", "bonus_inspect", "bonus_trace", "bonus_read", "bonus_rollup"}
WRITES = {"bonus_calculate", "bonus_allocate", "bonus_draft"}
ASK = {
    "name": "ask_user",
    "strict": False,
    "type": "function",
    "description": "把真实业务问题直接交给经办人并暂停。一次可问多项。不可与计算或导出一起提交。不要猜答案。",
    "parameters": {
        "type": "object",
        "properties": {
            "questions": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "source": {"type": "string", "description": "原件位置或用户原话"},
                        "question": {"type": "string", "description": "需要确认的具体选择"},
                        "impact": {"type": "string", "description": "用本案例子说明影响，不捏造数值"},
                    },
                    "required": ["source", "question", "impact"],
                },
            }
        },
        "required": ["questions"],
        "additionalProperties": False,
    },
}


def evidence_tool(allowed):
    """One explicit missing observation can be obtained without a manual mode switch."""
    return {
        "name": "need_evidence",
        "strict": False,
        "type": "function",
        "description": "若确实还缺一项会改变判断的依据，说明缺口，用原工具参数补查一次。禁止重复已知统计。",
        "parameters": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "哪项事实能改变哪一个判断？"},
                "tool": {"type": "string", "enum": sorted(READS & allowed)},
                "arguments": {"type": "object", "description": "所选工具的原始参数对象"},
            },
            "required": ["question", "tool", "arguments"],
            "additionalProperties": False,
        },
    }


def evidence_request(args, allowed):
    name = args.get("tool")
    if not isinstance(name, str) or name not in READS or name not in allowed:
        raise ValueError("仅可补查已授权的只读工具。")
    if not isinstance(args.get("question"), str) or not args["question"].strip():
        raise ValueError("请具体指出缺少的证据和影响。")
    params = args.get("arguments")
    if not isinstance(params, dict):
        raise ValueError("需提供只读工具的原始参数对象。")
    return name, params


def questions(call):
    values = strict_object(call["arguments"]).get("questions")
    if not isinstance(values, list) or not values:
        raise ValueError("需要说明具体问题、出处及影响。")
    fields = {"source", "question", "impact"}
    for item in values:
        if (
            not isinstance(item, dict)
            or set(item) != fields
            or not all(isinstance(v, str) and v.strip() for v in item.values())
        ):
            raise ValueError("逐项填写 source、question、impact，不得代填答案。")
    return values


def render_questions(values):
    return "\n\n".join(
        f"{n}. {q['question']}\n依据为{q['source']}。\n{q['impact']}" for n, q in enumerate(values, 1)
    )


class Decisions:
    """Count investigation effort since the last material outcome.

    Pivots are useful evidence, but a new combination of grouping keys is
    not a solved decision. No inference from award names or note wording.
    """

    def __init__(self):
        self.seen = set()
        self.notes = {}
        self.last_reply = -1
        self.reset()

    def reset(self):
        self.stalled = 0
        self.requests = Counter()
        self.probed = False
        self.failed_actions = 0

    def reply(self, pos):
        self.last_reply = pos
        self.reset()

    def _changed(self, rec):
        result = rec.result
        args = rec.args
        if rec.name == "bonus_draft" and result.get("revision"):
            patch = args.get("patch") or {}
            if isinstance(patch, dict):
                notes = patch.get("notes")
                if isinstance(notes, dict):
                    for key, value in notes.items():
                        if value is not None:
                            ident = fingerprint([key, value])
                            self.notes.setdefault(
                                ident, dict(field=key, value=value, at=rec.pos, revision=result["revision"])
                            )
        if result.get("status") == "invalid":
            return False
        if rec.name in WRITES and result.get("status") == "calculated" and result.get("result_id"):
            event = ("result", result["result_id"])
        elif rec.name == "bonus_draft" and result.get("revision"):
            patch = args.get("patch")
            if not isinstance(patch, dict) or not patch.keys() - {"notes"}:
                return False
            event = ("patch", {k: v for k, v in patch.items() if k != "notes"})
        elif rec.name == "bonus_export" and result.get("saved_attachment"):
            event = ("export", result.get("result_id"))
        else:
            return False
        key = fingerprint(event)
        if key in self.seen:
            return False
        self.seen.add(key)
        return True

    def observe(self, batch, new_page):
        # Process every receipt, even when an earlier one changed the draft.
        changes = [self._changed(r) for r in batch]
        if any(changes):
            self.reset()
            return
        self.requests.update(r.name for r in batch)
        if any(r.call["name"] == "need_evidence" for r in batch):
            self.probed = True
        if new_page:
            # Genuine new source pages are never limited by an absolute step count.
            self.reset()
        else:
            if self.mode == "act" and any(
                r.name in WRITES or r.name in {"ask_user", "bonus_export"} for r in batch
            ):
                self.failed_actions += 1
            self.stalled += 1

    @property
    def mode(self):
        if self.stalled >= 4:
            return "act"
        return "review" if self.stalled >= 2 else "research"

    def context(self):
        # Keep the first as well as recent notes when the same key was replaced.
        records = list(self.notes.values())
        notes = []
        budget = 4800
        for note in records[:1] + list(reversed(records[1:])):
            cost = len(json.dumps(note, ensure_ascii=False).encode())
            if cost <= budget:
                notes.append(dict(note, before_reply=note["at"] < self.last_reply))
                budget -= cost
        return dict(
            state=self.mode,
            stalled=self.stalled,
            operations=dict(self.requests),
            agent_notes=sorted(notes, key=lambda v: v["at"]),
            omitted_notes=len(records) - len(notes),
        )
