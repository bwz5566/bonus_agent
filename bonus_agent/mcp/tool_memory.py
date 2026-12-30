"""Rebuild one conversation's evidence window from its append-only tool journal.

This module knows nothing about awards, input names, business rules or amounts.
Only original receipts are used. No model summaries are promoted to evidence.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from collections import deque

from ..calculation_session import SessionStop, strict_object
from .native_decisions import Decisions, READS, questions


def encode(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def args_of(call):
    try:
        return strict_object(call["arguments"])
    except (KeyError, ValueError, TypeError):
        return {}


def edited(call):
    if call["name"] != "bonus_draft":
        return False
    args = args_of(call)
    return bool(args.get("execute") or args.get("patch") or args.get("sources"))


def write_conflicts(calls, frame):
    """Parallel observations are safe. Competing edits have no implicit ordering."""
    edits = [c for c in calls if c["name"] in frame["writers"] and (c["name"] != "bonus_draft" or edited(c))]
    revision = frame["revision"]
    if len(edits) > 1:
        return {
            c[
                "call_id"
            ]: f"同批含多次写入，未执行。请合并为一次修改或依次执行。现在的 revision 为 {revision}。"
            for c in edits
        }
    return {
        c["call_id"]: f"原件已有工作稿，请用当前 revision {revision} 局部续编。"
        for c in edits
        if c["name"] == "bonus_draft" and args_of(c).get("revision") != revision
    }


def recent(history):
    i = len(history)
    while i and history[i - 1]["type"] == "function_call_output":
        i -= 1
    while i and history[i - 1]["type"] == "function_call":
        i -= 1
    return i


@dataclass
class Receipt:
    call: dict
    result: dict
    pos: int
    annotation: bool = False

    @property
    def name(self):
        if self.call["name"] == "need_evidence":
            target = args_of(self.call).get("tool")
            if isinstance(target, str) and target in READS:
                return target
        return self.call["name"]

    @property
    def args(self):
        args = args_of(self.call)
        if self.call["name"] == "need_evidence":
            params = args.get("arguments")
            return params if isinstance(params, dict) else {}
        return args

    @property
    def writes(self):
        return not self.annotation and (
            edited(self.call) or self.name in ("bonus_calculate", "bonus_allocate")
        )

    @property
    def page(self):
        return (
            self.name in ("bonus_source", "bonus_inspect")
            and self.result.get("source_id")
            and isinstance(self.result.get("items"), list)
        )

    def identity(self):
        r = self.result
        return (r["source_id"], r.get("sheet"), r.get("layout"), r.get("columns"), self.args.get("group_by"))

    def facts(self):
        """An overlapping window isn't new. Preserve row positions, selection and units."""
        r = self.result
        if self.annotation or r.get("status") == "invalid":
            return
        if self.page:
            ident = self.identity()
            if not r["items"]:
                yield (ident, "empty", self.args.get("terms"), self.args.get("offset", 0))
            for row in r["items"]:
                yield (ident, row)
            return
        if self.name == "bonus_draft":
            if edited(self.call):
                yield (self.name, r.get("revision"), r.get("result_id"))
            elif "draft" in r:
                # Different subsets of the same blank sheet are still a blank
                # sheet. A populated field counts once, not once per permutation.
                yield (self.name, r.get("revision"))
                for key, value in r["draft"].items():
                    if value is not None:
                        yield (self.name, r.get("revision"), key, value)
            return
        if self.name == "bonus_rollup":
            for row in r.get("items", []):
                yield (self.name, r.get("result_id"), row)
            return
        yield (self.name, r)


class Memory:
    def __init__(self, history, annotations=()):
        self.history = history
        self.cut = recent(history)
        self.receipts = []
        self.anchor = None
        self.last_edit = -1
        self.last_user = -1
        self.tools = set()
        calls = {}
        batch = []
        seen = set()
        annotations = set(annotations)
        effective = None
        self.turns = []
        self.lookups = deque(maxlen=8)
        self.batch_signatures = []
        self.decisions = Decisions()
        for pos, item in enumerate(history):
            kind = item["type"]
            if kind == "message":
                if item.get("role") == "user":
                    self.last_user = pos
                    self.turns.clear()
                    self.lookups.clear()
                    self.batch_signatures.clear()
                    self.decisions.reply(pos)
                continue
            cid = item["call_id"]
            if kind == "function_call":
                if cid in calls:
                    raise SessionStop("重复的工具调用编号。")
                calls[cid] = item
                continue
            if cid not in calls:
                raise SessionStop("缺少工具调用记录。")
            rec = Receipt(calls.pop(cid), json.loads(item["output"]), pos)
            if (
                pos in annotations
                and rec.name == "bonus_draft"
                and effective
                and effective.pos > self.last_user
                and effective.result.get("status") == "calculated"
                and effective.result.get("result_id")
                and rec.result.get("status") in ("draft", "calculated")
                and rec.result.get("result_id")
                in (None, effective.result.get("basis_id") or effective.result["result_id"])
            ):
                rec.annotation = True
            self.receipts.append(rec)
            batch.append(rec)
            if rec.result.get("status") != "invalid":
                self.tools.add(rec.name)
            if rec.writes:
                self.last_edit = pos
                effective = rec
            if rec.result.get("revision") and edited(rec.call):
                self.anchor = rec
            if not calls:
                # A parallel call group is a single observation, even on resume.
                facts = set()
                new_page = False
                for receipt in batch:
                    keys = {hashlib.sha256(encode(f)).digest() for f in receipt.facts()}
                    if receipt.writes and receipt.result.get("status") != "invalid":
                        self.lookups.clear()
                    elif keys and (
                        receipt.name in READS or receipt.name in {"bonus_capabilities", "bonus_draft"}
                    ):
                        fresh = len((keys - seen) - facts)
                        self.lookups.append(
                            dict(
                                tool=receipt.name,
                                source=receipt.result.get("source"),
                                sheet=receipt.result.get("sheet"),
                                added=fresh,
                                overlap=len(keys) - fresh,
                            )
                        )
                    if (
                        receipt.page
                        and receipt.result["items"]
                        and not receipt.args.get("group_by")
                        and len(keys - seen) * 2 > len(keys)
                    ):
                        new_page = True
                    facts.update(keys)
                self.decisions.observe(batch, new_page)
                self.batch_signatures.append(
                    tuple(sorted(encode((r.name, r.args, r.result.get("error"))) for r in batch))
                    if all(r.result.get("status") == "invalid" for r in batch)
                    else None
                )
                new = len(facts - seen)
                if new and any(
                    b.writes and edited(b.call) and b.result.get("status") != "invalid" for b in batch
                ):
                    self.turns.clear()
                self.turns.append((new, len(facts)))
                seen.update(facts)
                batch = []
        if calls:
            raise SessionStop("上一次工具执行未完成，请核对回执。")

    def covered_page(self, params):
        """Replay a complete subrange from this host's immutable source receipts.

        Never use notes, a sample from the prompt or a row count as data. A
        partial hit goes back to MCP (including pages split by the byte cap).
        """
        start, size = params.get("offset", 0), params.get("limit", 40)
        if type(start) is not int or start < 0 or type(size) is not int or not 1 <= size <= 100:
            return None

        def scope(q):
            return encode({k: v for k, v in q.items() if k not in ("offset", "limit")})

        if not params.get("revision") or not params.get("source"):
            return None
        want = scope(params)
        for rec in reversed(self.receipts):
            if rec.name != "bonus_source" or not rec.page or rec.result.get("status") == "invalid":
                continue
            if rec.result.get("source") != params["source"] or scope(rec.args) != want:
                continue
            count = rec.result.get("count")
            first = rec.args.get("offset", 0)
            if type(count) is not int or type(first) is not int or not first <= start < count:
                continue
            end = min(count, start + size)
            rows = rec.result["items"]
            if end <= first + len(rows) <= count:
                return dict(
                    rec.result,
                    items=rows[start - first : end - first],
                    next_offset=end if end < count else None,
                )
        return None

    def repeat_failure(self):
        tail = self.batch_signatures[-3:]
        if len(tail) == 3 and tail[0] and len(set(tail)) == 1:
            return True
        # Re-reading documentation, changing a note or minting another revision is not a fix.
        # Count identical failed writes only, and reset on fresh evidence or a successful edit.
        if not self.receipts or self.receipts[-1].result.get("status") != "invalid":
            return False
        recent_errors = []
        for r in reversed(self.receipts):
            if (
                r.pos <= self.last_user
                or r.page
                or r.name in ("bonus_check_claims", "bonus_read", "recall_answer")
            ):
                break
            if not r.writes:
                continue
            if r.result.get("status") != "invalid":
                break
            inputs = dict(r.args)
            if r.name == "bonus_draft":
                inputs.pop("revision", None)
                if isinstance(inputs.get("patch"), dict):
                    inputs["patch"] = {k: v for k, v in inputs["patch"].items() if k != "notes"}
            recent_errors.append(encode([r.name, inputs, r.result.get("error")]))
            if len(recent_errors) == 5:
                return recent_errors.count(recent_errors[0]) >= 3
        return False

    def verification(self, result_id):
        """Index completed observations, never infer business approval from their number."""
        if not result_id or self.last_edit <= self.last_user:
            return {}
        seen = {}
        repeats = 0
        for r in self.receipts:
            if r.pos <= self.last_edit or r.name not in READS | {"amount_reconcile", "bonus_check_claims"}:
                continue
            args, out = r.args, r.result
            if out.get("error") or out.get("status") not in (None, "ok", "matched", "observed", "calculated"):
                continue
            if r.name == "amount_reconcile":
                if out.get("matches") is not True:
                    continue
            elif r.name not in ("bonus_source", "bonus_inspect"):
                if args.get("result_id") != result_id or out.get("result_id") != result_id:
                    continue
                if r.name == "bonus_check_claims" and out.get("status") != "matched":
                    continue
            # An equal subtotal with a different filter or precision isn't a duplicate.
            key = hashlib.sha256(encode([r.name, args, out])).digest()
            entry = seen.pop(key, None)
            if entry:
                entry["times"] += 1
                repeats += 1
            else:
                label = {
                    k: args[k]
                    for k in (
                        "source",
                        "sheet",
                        "view",
                        "measures",
                        "group_by",
                        "metric",
                        "offset",
                        "limit",
                        "digits",
                        "line_digits",
                    )
                    if k in args
                }
                entry = dict(tool=r.name, times=1, parameters=encode(label).decode()[:180])
                if r.name == "amount_reconcile":
                    entry.update(
                        amount=str(out.get("amount", ""))[:64], difference=str(out.get("difference", ""))[:64]
                    )
            seen[key] = dict(entry, at=r.pos)
        if not seen:
            return {}
        return dict(result_id=result_id, distinct=len(seen), repeats=repeats, recent=list(seen.values())[-6:])

    def objections(self, result_id):
        """An unrelated match, another view or re-running an unchanged plan cannot clear an objection."""
        if not result_id:
            return []
        pending = {}
        for r in self.receipts:
            if r.name != "bonus_check_claims" or r.result.get("result_id") != result_id:
                continue
            view = r.result.get("view", r.args.get("view", "objects"))
            for report in r.result.get("reports") or []:
                if not isinstance(report, dict) or not report.get("id"):
                    continue
                signature = encode([view, report["id"], report.get("source")])
                if report.get("status") in ("mismatch", "counterexample"):
                    pending[signature] = dict(
                        view=view,
                        claim=report["id"],
                        source=report.get("source"),
                        example=report.get("example"),
                    )
                elif report.get("status") == "matched" and report.get("tested", 0) > 0:
                    pending.pop(signature, None)
        return list(pending.values())

    @property
    def mode(self):
        # Do not count the number of steps or penalize truly new pages.
        turns = self.turns[-5:]
        if not turns:
            return "normal"
        if turns[-1][0]:
            # Overlapping pages are still progress. Warn on substantial overlap,
            # but never take a genuine new observation away from the Agent.
            return (
                "notice"
                if all(0 < n * 10 < total for n, total in turns[-2:]) and len(turns) > 1
                else "normal"
            )
        stalls = sum(n == 0 for n, _ in turns)
        if stalls >= 4 and turns[-2][0] == 0:
            return "resolve"
        if stalls >= 2 and (turns[-2][0] == 0 or stalls >= 3):
            return "recover"
        return "notice"

    def referenced_tables(self, sources, reference_text, limit):
        """Collect previously observed table rows by physical location across pages.

        Reference numbers select supporting evidence only. Preserve distinct
        locations and files, explicitly mark gaps, never fill in missing cells.
        """
        pattern = r"(?:表|table)\s*#?\s*([0-9]+)(?![0-9])"
        refs = set(re.findall(pattern, reference_text, flags=re.I))
        if not refs:
            return [], set()
        groups = {}
        for rec in reversed(self.receipts):
            if not rec.page or rec.result.get("status") == "invalid":
                continue
            r = rec.result
            sid = r["source_id"]
            if sources and sources.get(r.get("source")) != sid:
                continue
            for row in r["items"]:
                if (
                    not isinstance(row, list)
                    or len(row) != 3
                    or row[1] != "table"
                    or not isinstance(row[0], str)
                ):
                    continue
                loc = re.fullmatch(r"(.+) 行([0-9]+)", row[0])
                if not loc:
                    continue
                labels = re.findall(pattern, loc[1], flags=re.I)
                if not labels or labels[-1] not in refs:
                    continue
                doc = groups.setdefault((sid, loc[1]), {})
                doc.setdefault(int(loc[2]), (rec, row))
        pages = []
        rows_used = set()
        for (sid, loc), doc in groups.items():
            positions = sorted(doc)
            first = doc[positions[0]][0]
            ref = dict(
                source=first.result.get("source"),
                source_id=sid,
                location=loc,
                call_ids=list(dict.fromkeys(rec.call["call_id"] for rec, row in doc.values())),
                partial=True,
                consecutive_from_first=positions == list(range(1, len(doc) + 1)),
                items=[doc[k][1] for k in positions],
            )
            cost = len(encode(ref))
            if cost > limit:
                continue
            limit -= cost
            pages.append(ref)
            rows_used.update((sid, encode(v)) for v in ref["items"])
        return pages, rows_used

    def reply_sources(self, sources, files):
        """Only the first view after a forwarded question may focus the older page samples."""
        if not sources or self.last_user != len(self.history) - 1 or self.last_user <= self.last_edit:
            return {}
        cursor = self.last_user - 1
        if cursor >= 0 and self.history[cursor].get("role") == "assistant":
            cursor -= 1
        selected = {}
        for rec in reversed(self.receipts):
            if rec.pos != cursor:
                break
            cursor -= 1
            if rec.name != "ask_user" or rec.result.get("status") != "forwarded":
                continue
            try:
                batch = questions(rec.call)
            except ValueError:
                return {}
            for item in batch:
                # Exact source references are retrieval hints only. Never bind or
                # resolve a field by string matching. Fall back for unnamed sources.
                where = item["source"].casefold()
                matched = []
                for code in sources:
                    filename = files.get(code, {}).get("name")
                    if (filename and filename.casefold() in where) or re.search(
                        r"(?<![a-z0-9_])" + re.escape(code.casefold()) + r"(?![a-z0-9_])", where
                    ):
                        matched.append(code)
                if not matched:
                    return {}
                selected.update((code, sources[code]) for code in matched)
        return selected

    def evidence(self, sources, limit, *, keep_latest=True, exclude=()):
        """Each source/sheet gets a turn before a second page from another.

        Carry complete rows and locations. Never cut a string, join cell fragments,
        or present the absence of a row in a shortened page as proof of absence.
        """
        buckets = {}
        seen = set()
        omitted = 0
        for rec in reversed(self.receipts):
            if not rec.page or rec.result.get("status") == "invalid":
                continue
            r = rec.result
            sid = r["source_id"]
            if sources and (
                sid not in sources.values() or (r.get("source") and sources.get(r["source"]) != sid)
            ):
                continue
            ident = encode(rec.identity())
            rows = []
            for row in r["items"]:
                fact = (ident, encode(row))
                if (sid, fact[1]) in exclude:
                    continue
                if fact not in seen:
                    rows.append(row)
                    seen.add(fact)
            if keep_latest and rec.pos >= self.cut:
                continue
            if not rows and r["items"]:
                continue
            entry = {
                k: r[k]
                for k in (
                    "source",
                    "source_id",
                    "name",
                    "sheet",
                    "columns",
                    "layout",
                    "images",
                    "count",
                    "next_offset",
                )
                if k in r
            }
            entry.update(
                request={
                    k: v for k, v in rec.args.items() if k not in ("revision", "source_id", "source", "sheet")
                },
                call_id=rec.call["call_id"],
                items=rows,
                partial=len(rows) != len(r["items"]),
            )
            buckets.setdefault((sid, r.get("sheet")), deque()).append(entry)
        # Pass one reserves space for other sheets. Large documents cannot
        # consume the entire evidence budget before even one row of a smaller
        # source has been seen. Fill spare space with complete earlier pages.
        pages = []
        first = True
        while buckets:
            order = list(buckets)
            for i, key in enumerate(order):
                page = buckets[key].popleft()
                if not buckets[key]:
                    del buckets[key]
                reserve = min(limit // 2, (len(order) - i - 1) * 1700) if first else 0
                available = limit - reserve
                cost = len(encode(page))
                if cost > available:
                    rows = page["items"]
                    page.update(items=[], partial=True)
                    used = len(encode(page))
                    for row in rows:
                        size = len(encode(row)) + 1
                        if used + size <= available:
                            page["items"].append(row)
                            used += size
                        else:
                            omitted += 1
                    cost = len(encode(page))
                    if not page["items"] or cost > available:
                        continue
                pages.append(page)
                limit -= cost
            first = False
        return pages, omitted

    def checks(self, result_id, limit, *, keep_latest):
        # Never attach a stale result to an edit, a correction or a new user turn.
        if not result_id or self.last_user > self.last_edit:
            return []
        out = []
        seen = set()
        for rec in reversed(self.receipts):
            if rec.pos <= self.last_edit:
                break
            r = rec.result
            if rec.name not in (
                "bonus_rollup",
                "bonus_check_claims",
                "bonus_export",
                "bonus_read",
                "bonus_trace",
            ):
                continue
            if r.get("result_id") != result_id or (keep_latest and rec.pos >= self.cut):
                continue
            fingerprint = encode(r)
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            if len(fingerprint) <= limit:
                out.append(r)
                limit -= len(fingerprint)
            elif rec.name == "bonus_check_claims":
                out.append(
                    dict(
                        status=r.get("status"),
                        result_id=result_id,
                        partial=True,
                        notice="核对详情未展开，存在异议时必须查明，不能据此认定通过。",
                    )
                )
        return out[::-1]

    def audit(self):
        return dict(
            mode=self.mode,
            stalled=self.decisions.stalled,
            failed_writes=self.decisions.failed_actions,
            decision=self.decisions.mode,
            turns=self.turns[-5:],
            user_index=self.last_user,
            edit_index=self.last_edit,
            revision=self.anchor.result["revision"] if self.anchor else None,
        )

    def guidance(self):
        if self.mode == "normal":
            return ""
        if self.mode == "notice":
            return "已有读取或查证发生重叠。检查已读原文及错误回执，勿仅改变页大小或重排分组字段。"
        if self.mode == "recover":
            return (
                "多次查证没有新增证据，已自动合并不同来源原文和当前草稿。"
                "先判断是否仍有会改变金额的未决问题，有则集中提问。否则根据已有依据推进未完成的计算或核对，"
                "不要把中间量当作最终金额。只在确有缺页或具体反例时补读。"
            )
        return (
            "重复查证仍未推进。本轮先解决阻塞。若已足够请直接提交局部修正、完成计算或导出；"
            "若缺失业务依据，指出原件、具体分歧及影响并提问。技术故障说明出错位置和尝试过的动作，不要求用户猜参数。"
        )
