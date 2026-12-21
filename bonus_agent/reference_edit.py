"""One author-selected correction on the current, unapproved reference draft.

Only the server selects a writable component. A complete replacement proposal
or a business question is always possible. No review or approval lives here.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import json

from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError


def _size(value):
    return len(json.dumps(value, ensure_ascii=False, default=str))


@dataclass(frozen=True)
class ReferenceEdit:
    draft: dict
    path: tuple
    digest: str

    @property
    def token(self):
        return fingerprint([self.digest, self.path])[:16]

    def offer(self, *, show_full):
        packet = {"id": self.token, "path": list(self.path)}
        if not show_full:
            packet["current"] = deepcopy(self._part())
        return packet

    def _part(self):
        item = self.draft
        for key in self.path:
            item = item[key]
        return item

    def apply(self, reply):
        change = reply.get("reference_edit")
        if (set(reply) != {"reference_edit"} or not isinstance(change, dict)
                or set(change) != {"id", "replacement"} or change["id"] != self.token
                or self.digest != fingerprint(self.draft)):
            raise ValueError("局部修正与本次草稿不一致。请根据当前原件重新提交完整取数方案。")
        new = change["replacement"]
        if not isinstance(new, dict) or not new or fingerprint(new) == fingerprint(self._part()):
            raise ValueError("局部修正缺少实际变化。请核对原件后提交完整取数方案。")
        if self.path[0] == "datasets":
            old = self._part()
            if (not isinstance(new.get("fields"), dict) or not isinstance(new.get("sources"), list)
                    or not set(old["fields"]) <= set(new["fields"])
                    or len(old["sources"]) != len(new["sources"])
                    or any(not isinstance(b, dict) or a["sheet"] != b.get("sheet")
                           for a, b in zip(old["sources"], new["sources"]))):
                raise ValueError("局部修正漏掉原字段或变更了来源。需要换表、删除字段时请提交完整取数方案。")
        proposal = deepcopy(self.draft)
        node = proposal
        for key in self.path[:-1]:
            node = node[key]
        node[self.path[-1]] = deepcopy(new)
        return proposal


def reference_edit(draft, error, issue=None):
    """Only for one immediate retry triggered by a real local program error."""
    if (not isinstance(error, ProgramError) or error.owner != "reference_mapping"
            or not isinstance(draft, dict) or draft.get("questions")
            or not isinstance(draft.get("datasets"), dict) or not isinstance(draft.get("checks"), list)
            or draft.keys() - {"datasets", "checks", "history_contract", "structural_checks", "source_checks", "questions"}
            or error.details.get("raw_candidate_digest") != fingerprint(draft)):
        return None
    if issue:
        path = issue["path"]
        if (issue["code"] != "reference_check_unsupported_operator" or len(path) < 3
                or path[0] != "checks" or path[2] != "expr" or type(path[1]) is not int
                or not 0 <= path[1] < len(draft["checks"])):
            return None
        check = draft["checks"][path[1]]
        if not isinstance(check, dict) or not isinstance(check.get("expr"), dict):
            return None
        path = ("checks", path[1], "expr")
    else:
        if (error.details.get("physical_required_value_missing") is not True
                and error.details.get("failure_code") not in ("lookup_duplicate", "lookup_empty")):
            return None
        ds = draft["datasets"].get(error.dataset)
        if (not isinstance(ds, dict) or not ds.get("fields") or not isinstance(ds["fields"], dict)
                or not isinstance(ds.get("sources"), list) or not ds["sources"]
                or any(not isinstance(src, dict) or not src.get("sheet") for src in ds["sources"])):
            return None
        path = ("datasets", error.dataset)
    result = ReferenceEdit(deepcopy(draft), path, fingerprint(draft))
    if _size(result._part()) <= 16000:
        return result
    return None


EDIT_INSTRUCTIONS = (
    '本次可只修正 input.reference_edit.path 指定的一个对象。'
    '当前内容见 candidate 对应位置或 input.reference_edit.current。'
    '仅返回 {"reference_edit":{"id":"照抄本次id","replacement":修正后该位置的完整对象}}。'
    '程序保留其余内容，整体重新校验并独立复核。不得靠放宽约束、跳过记录或修改规则消除反例。'
    '如需改变其他位置、删除字段或换表，返回完整 datasets 和 checks。真实业务疑义可照常提问。'
)
