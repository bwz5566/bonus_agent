"""User interaction belongs to the calling Agent. No process or approval on the MCP server."""

from __future__ import annotations

from .calculation_run import NeedEvidence, fingerprint


class WaitingForUser(RuntimeError):
    def __init__(self, card):
        self.card = card
        super().__init__(card["question"])


def issue_id(card):
    return fingerprint({k: v for k, v in card.items() if k != "issue_id"})


def present(card):
    """A short text fallback for chat hosts without native question controls."""
    details = card["details"]
    prefix = f"「{card['stage']}」"
    lines = [prefix + card["problem"].removeprefix(prefix)]
    if details.get("impact"):
        lines.append(str(details["impact"]))
    if details.get("example"):
        lines.append("举例　" + str(details["example"]))
    if details.get("field") and not details.get("faults"):
        lines.append("待修字段　" + str(details["field"]))
    for key, tag in (("reason", "核对依据"), ("selected", "建议选项")):
        if details.get(key):
            lines.append(tag + "　" + str(details[key]))
    refs = list(details.get("citations", {}).values())
    if details.get("location"):
        refs.append(details["location"])
    for ref in refs:
        if isinstance(ref, dict):
            lines.append(f"依据　{ref.get('source', '')} {ref.get('row', '')}　{ref.get('text', '')}")
        else:
            lines.append("位置　" + str(ref))
    if details.get("original"):
        lines.append("原审核意见　" + str(details["original"]))
    comparisons = details.get("comparisons", [])
    for pos, source in enumerate(details.get("sources", [])):
        sheet = source.get("sheet") or ""
        lines.append(f"依据　{source['file']} {sheet} 第 {source['row']} 行「{source['quote']}」")
        if pos >= len(comparisons) or not isinstance(comparisons[pos], dict):
            continue
        r = comparisons[pos]
        if details.get("view") == "population" and {"tested", "extra", "missing"} <= r.keys():
            lines.append(f"对照原表 {r['tested']} 行，按核对条件应计却漏掉 {r['missing']} 行，"
                         f"应排除却计入 {r['extra']} 行。")
            if r.get("example"):
                example = r["example"]
                action = "应计入，实际被排除" if example["expected"] else "应排除，实际被计入"
                lines.append(f"例如 {example['source']}，按核对条件{action}。")
            continue
        if details.get("view") == "bindings" and r.get("location"):
            lines.append(f"原表回读　{r['location']}，实际表头为「{r.get('actual')}」，"
                         f"应为「{r.get('expected')}」。此项只核对选列。")
            if r.get("observed") is not None and r["observed"] != r.get("actual"):
                lines.append(f"首次读取的表头为「{r['observed']}」，与本次回读不一致。")
            continue
        if not {"tested", "mismatched", "missing"} <= r.keys():
            continue
        lines.append(f"实测　适用 {r['tested']} 条，差异 {r['mismatched']} 条，缺值 {r['missing']} 条。")
        if isinstance(r.get("example"), dict):
            x = r["example"]
            actual = "缺失" if x.get("actual") is None else x["actual"]
            expected = "缺失" if x.get("expected") is None else x["expected"]
            lines.append(f"举例　{x.get('key','')} 的实际值为 {actual}，按核对条件应为 {expected}。")
    if details.get("assessment"):
        lines.append("复判　" + str(details["assessment"]["evidence"]))
    if details.get("faults") and isinstance(details.get("issues"), list):
        if card["problem"].startswith(str(details["field"]) + "：发现 "):
            lines[0] = f"「{card['stage']}」有 {len(details['issues'])} 处需要核对。"
        lines[1:1] = [f"{i}、{reason}" for i, reason in enumerate(details["issues"], 1)]
    elif details.get("issues"):
        issues = details["issues"]
        if isinstance(issues, list):
            lines.extend(f"{i}、{v}" for i, v in enumerate(issues, 1))
        else:
            lines.append("待核对　" + str(issues))
    if details.get("error"):
        lines.append("核对未完成　" + str(details["error"].get("message", "")))
    if card["choices"].get("accept"):
        lines.append("建议　" + card["choices"]["accept"])
    lines.append(card["question"])
    return "\n".join(lines)


class Dialogue:
    def __init__(self, journal, spec, notify=None):
        from .calculation_feedback import CONTRACT_VERSION

        self.j = journal
        self.context = fingerprint([CONTRACT_VERSION, spec])
        self.notify = notify

    def announce(self, stage, problem, **facts):
        notice = dict(context=self.context, stage=stage, problem=problem, **facts)
        self.j.capture("issue-notice", notice)
        if self.notify:
            self.notify(event="issue_detected", **notice)

    def _read(self):
        if not self.j.has("interaction"):
            return None
        card = self.j.read("interaction")
        if card["context"] != self.context or card["issue_id"] != issue_id(card):
            raise NeedEvidence("当前原件、问题内容或校验版本已变化，旧答复不能使用。")
        return card

    def _reply(self, card):
        key = "reply-" + card["issue_id"]
        if not self.j.has(key):
            return None
        reply = self.j.read(key)
        if (
            reply.get("issue_id") != card["issue_id"]
            or reply.get("choice") not in card["choices"]
            or reply.get("seal") != fingerprint([card, reply["choice"], reply.get("note")]
                        + (["allocation"] if reply.get("allocation_only") else []))
        ):
            raise NeedEvidence("问题答复或版本已变化，请重新核对。")
        return reply

    def pending(self):
        card = self._read()
        if card:
            reply = self._reply(card)
            if not reply:
                raise WaitingForUser(card)
            if reply["choice"] == "amend":
                return reply
        return None

    def answer(self, ident, choice, note="", *, allocation_only=False):
        card = self._read()
        if not card or card["issue_id"] != ident or self._reply(card):
            raise NeedEvidence("找不到当前待确认的问题，可能已经答复或版本发生变化。")
        if choice == "pause":
            raise WaitingForUser(card)
        note = note.strip()
        if choice not in card["choices"] or (choice == "amend") != bool(note):
            raise NeedEvidence("请按当前问题的选项答复。只有补充或更正时需要填写非空说明。")
        reply = dict(issue_id=ident, choice=choice, note=note, seal=fingerprint([card, choice, note]))
        if allocation_only:
            if choice!="amend" or card["stage"] not in ("人员与角色分配","人员分配","人员分配独立复核"):
                raise NeedEvidence("只改分配仅适用于现有人员分配问题。")
            reply.update(allocation_only=True,seal=fingerprint([card,choice,note,"allocation"]))
        self.j.put("reply-" + ident, reply)
        if self._read() != card or self._reply(card) != reply:
            raise NeedEvidence("未能从原问题读回刚提交的答复。请核对当前版本，尚未继续核算。")
        return reply

    def ask(
        self, stage, problem, *, subject, suggestion=None, details=None, announce=True, allow_amend=True
    ):
        if self.pending():
            raise NeedEvidence("本版已收到更正，请在新版本重新核对。")
        choices = {"amend": "补充判定依据或更正口径，建新版重算", "pause": "暂停，保留当前进度"}
        if not allow_amend:
            del choices["amend"]
        if suggestion:
            choices = {"accept": suggestion, **choices}
        card = dict(
            status="awaiting_user",
            context=self.context,
            stage=stage,
            problem=problem,
            subject=fingerprint(subject),
            details=details or {},
            choices=choices,
            question=(
                "是否采用这条处理建议？仅确认本次问题，不确认总额。"
                if suggestion
                else "请补充能决定本次处理的依据，或暂停核对。"
            ),
        )
        card["message"] = present(card)
        card["issue_id"] = issue_id(card)
        reply = self._reply(card)
        if reply:
            if reply["choice"] != "accept":
                raise NeedEvidence("本版问题未获确认。")
            return
        self.j.capture("interaction", card)
        if announce:
            self.announce(stage, problem)
        if self.notify:
            self.notify(event="awaiting_user", **card)
        raise WaitingForUser(card)
