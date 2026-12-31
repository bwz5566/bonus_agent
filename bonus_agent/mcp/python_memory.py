"""Separate notebook commits, lookups and outcomes. Never execute submitted code here."""

import ast
import hashlib
import json
from .python_evidence import reference

REDIRECT = 2
STOP = 8


def _signature(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()


def inspect_code(code):
    """Conservative hints. Only send display-only scripts to temporary execution.
    Unknown constructs still go to CPython in the guest, with its usual diagnostics.
    """
    if not code or len(code) > 64000:
        return "edit", _signature(code)
    try:
        tree = ast.parse(code)
        # Do not count the same saved computation under a different label or with
        # different progress messages as an advance. Never use this key for caching.
        body = [
            s
            for s in tree.body
            if not (
                isinstance(s, ast.Expr)
                and isinstance(s.value, ast.Call)
                and isinstance(s.value.func, ast.Name)
                and s.value.func.id == "print"
            )
        ]
        key = _signature([ast.dump(s) for s in body] or ast.dump(tree))
    except (ValueError, SyntaxError, RecursionError, OverflowError):
        return "edit", _signature(code)
    writes = False
    printed = False
    derived = False
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.ClassDef, ast.AugAssign, ast.Delete, ast.NamedExpr)):
            return "derive", key
        if isinstance(n, (ast.Assign, ast.AnnAssign)):
            writes = True
            # A scalar used only as a loop temporary is not a new reusable stage.
            # Accumulating into a collection or updating a running sum still counts.
            if (
                n in tree.body
                and isinstance(n.value, ast.Call)
                and (
                    (
                        isinstance(n.value.func, ast.Name)
                        and n.value.func.id not in {"table", "len", "type", "list", "str", "repr", "range"}
                    )
                    or isinstance(n.value.func, ast.Attribute)
                )
            ):
                derived = True
            if n in tree.body and isinstance(
                n.value, (ast.DictComp, ast.ListComp, ast.SetComp, ast.BinOp, ast.Compare, ast.IfExp)
            ):
                derived = True
            if isinstance(n, ast.Assign) and any(
                isinstance(t, (ast.Attribute, ast.Subscript)) for t in n.targets
            ):
                derived = True
        if isinstance(n, ast.Call):
            if isinstance(n.func, ast.Name):
                if n.func.id == "print":
                    printed = True
                elif n.func.id not in {
                    "sum",
                    "min",
                    "max",
                    "any",
                    "all",
                    "D",
                    "money",
                    "Decimal",
                    "round",
                    "Counter",
                    "sorted",
                    "len",
                    "str",
                    "int",
                    "type",
                    "list",
                    "repr",
                    "enumerate",
                    "zip",
                    "range",
                    "table",
                    "isinstance",
                    "tuple",
                    "set",
                    "dict",
                    "reversed",
                }:
                    writes = True
            elif isinstance(n.func, ast.Attribute):
                if n.func.attr in {
                    "append",
                    "add",
                    "extend",
                    "update",
                    "setdefault",
                    "insert",
                    "remove",
                    "clear",
                    "pop",
                    "sort",
                }:
                    writes = derived = True
                elif n.func.attr not in {
                    "items",
                    "keys",
                    "values",
                    "get",
                    "strip",
                    "split",
                    "join",
                    "format",
                    "startswith",
                    "endswith",
                    "lower",
                    "upper",
                    "count",
                    "index",
                }:
                    writes = True
            else:
                writes = True
        if isinstance(n, (ast.Assert, ast.With, ast.Raise, ast.ImportFrom, ast.Import)):
            writes = True
    if printed and not writes:
        return "display", key
    return ("derive" if derived and writes else "setup"), key


def scope(state):
    return _signature(
        [
            state["inputs"].get("revision"),
            state.get("notebook_id"),
            state["known"],
            [
                state["history"][d["reply_at"]]
                for d in state.get("discussions", [])
                if d["reply_at"] is not None
            ],
        ]
    )


def cached_probe(state, code):
    # Only the exact same request in the same notebook and decision scope is reusable.
    # A changed row slice, new answer or revised computation must never hit this cache.
    version = scope(state)
    for s in reversed(state["steps"]):
        if (
            s.get("scope") == version
            and s["code"] == code
            and s["feedback"]["status"] == "observed"
            and not s["feedback"].get("cached")
        ):
            return dict(
                s["feedback"],
                cached=True,
                notice="原查询与版本完全相同，复用原回执。没有保存变量，请据此推进。",
            )


def recount_advance(step, trail):
    """Credit a new executable derivation in the saved source-only workspace once."""
    f = step["feedback"]
    if (
        f.get("section") != "rules"
        or f.get("status") != "observed"
        or step.get("kind") != "derive"
        or not step.get("signature")
        or f.get("cached")
    ):
        return False
    if any(
        prev.get("scope") == step["scope"]
        and prev["feedback"].get("section") == "rules"
        and prev["feedback"]["status"] == "observed"
        and (
            prev.get("signature") == step["signature"]
            or (
                f.get("output", "").strip()
                and prev["feedback"].get("output", "").strip() == f["output"].strip()
            )
        )
        for prev in trail
    ):
        return False
    try:
        parsed = ast.parse(step["code"])
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        return False
    return any(
        isinstance(n, (ast.AugAssign, ast.BinOp, ast.DictComp, ast.ListComp, ast.SetComp))
        for n in ast.walk(parsed)
    )


def record(state, cell, code, receipt, prior, kind, key, note="", goal="", order=None):
    """Record one paid action atomically with its durable notebook or error."""
    trail = state["steps"]
    status = receipt.get("status")
    seq = len(trail) + 1
    accepted = status in ("saved", "preview")
    previous = state.setdefault("outcomes", {})
    duplicate = any(
        s.get("signature") == key and s["feedback"]["status"] in ("saved", "preview")
        for s in trail[state.get("context_start", 0) :]
    )
    if accepted:
        # Downstream code was replayed, but old outputs and conclusions were not
        # observed on this version. Retire them from context, keep the full journal.
        names = order if order is not None else list(previous)
        if cell in names:
            for name in names[names.index(cell) :]:
                previous.pop(name, None)
                state["notes"].pop(name, None)
        if code:
            previous[cell] = dict(
                step=seq,
                kind=kind,
                output=receipt.get("output", "")[:650],
                variables=receipt.get("bindings", {}),
            )
            if note:
                state["notes"][cell] = note[:600]
    milestone = bool(
        accepted
        and code
        and not duplicate
        and (kind == "derive" or (status == "preview" and "report" in receipt.get("bindings", {})))
    )
    if status in ("reviewed", "verified"):
        milestone = True
    if (
        status == "observed"
        and state.get("review_workspace")
        and recount_advance(dict(feedback=receipt, scope=prior, code=code, signature=key, kind=kind), trail)
    ):
        milestone = True
    if status == "invalid" and code and cell != "probe":
        state["repair_step"] = seq
    elif accepted or status in ("reviewed", "verified"):
        state.pop("repair_step", None)
    if status == "recalled" and receipt.get("new_topics"):
        # Materially new evidence, not a calculated result.
        state["idle"] = max(0, state.get("idle", 0) - 1)
    else:
        state["idle"] = 0 if milestone else state.get("idle", 0) + 1
    if milestone:
        state["last_advance"] = seq
    if accepted and code and not duplicate:
        state["next_goal"] = goal[:380]
    if status == "observed":
        output = receipt.get("output", "").strip()
        identical = next(
            (
                s
                for s in trail[state.get("context_start", 0) :]
                if s["feedback"]["status"] == "observed"
                and s.get("scope") == prior
                and s["feedback"].get("output", "").strip() == output
            ),
            None,
        )
        if identical:
            receipt["same_output_as"] = identical["seq"]
        elif output:
            state.setdefault("lookups", []).append(seq)
    trail.append(
        dict(
            seq=seq,
            cell=cell,
            code=code,
            feedback=receipt,
            scope=prior,
            signature=key,
            kind=kind,
            advance=milestone,
            idle=state["idle"],
        )
    )
    if state["idle"] >= STOP:
        state.update(
            status="stalled",
            stop_reason=f"连续 {state['idle']} 次调用没有新增可复算成果。已保留第 {state.get('last_advance', 0)} 步进度及最近错误，停止付费请求。",
        )


def phase(state):
    if state.get("status") == "stalled":
        return "stalled"
    if state.get("repair_step") or (
        len(state.get("steps", [])) > state.get("context_start", 0)
        and state["steps"][-1]["feedback"]["status"] == "invalid"
    ):
        return "repair"
    if state.get("preview"):
        return "audit"
    if state.get("idle", 0) >= REDIRECT:
        return "advance"
    return "build" if state.get("last_advance") else "start"


def view(state, compact=False):
    """Questions and verified answers are separate messages. Never compact them into a model note."""
    trail = state["steps"]
    recent = []
    for step in reversed(trail[max(0, len(trail) - 3, state.get("context_start", 0)) :]):
        f = step["feedback"]
        status = f["status"]
        item = {
            k: f[k] for k in ("status", "failed", "error", "notice", "same_output_as", "topics") if k in f
        }
        item.update(cell=step["cell"], step=step.get("seq"))
        if status == "invalid" and not recent:
            item["rejected_code"] = step["code"][: 4500 if compact else 14000]
        if status == "observed" and not recent:
            item["temporary_query"] = step["code"][:600]
        if f.get("output") and not recent:
            item["output"] = f["output"][: 1600 if compact else 9500]
        recent.insert(0, item)
    receipts = []
    repair = None
    if state.get("repair_step") and state["repair_step"] != len(trail):
        target = trail[state["repair_step"] - 1]
        repair = dict(
            cell=target["cell"],
            rejected_code=target["code"][: 4500 if compact else 14000],
            error=target["feedback"].get("error"),
            failed=target["feedback"].get("failed"),
        )
    room = 900 if compact else 3200
    for n in reversed(state.get("lookups", [])):
        step = trail[n - 1]
        if n == len(trail) or step["scope"] != scope(state):
            continue
        receipts.append(
            dict(step=n, query=step["code"][:220], excerpt=step["feedback"]["output"][: min(room, 900)])
        )
        room -= len(receipts[-1]["excerpt"]) + 220
        if room < 150:
            break
    outcomes = {}
    for name, o in state.get("outcomes", {}).items():
        if name in state["cells"]:
            outcomes[name] = dict(
                step=o["step"],
                variables=o.get("variables", {}),
                result=o["output"][: 160 if compact else 650],
                note=state["notes"].get(name, ""),
            )
    return dict(
        files=state["inputs"]["files"],
        original_evidence=reference(state, compact),
        confirmed_answers=state["known"],
        saved_python=state["cells"],
        outcomes=outcomes,
        lookups=receipts,
        preview=state.get("preview"),
        current=dict(
            phase=phase(state),
            unresolved_error=repair,
            last_advance=state.get("last_advance"),
            idle=state.get("idle", 0),
            next_goal=state.get("next_goal", ""),
            recent=recent,
        ),
    )
