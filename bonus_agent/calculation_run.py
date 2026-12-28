"""Evidence-bound execution and bounded repairs on the Agent side."""

from __future__ import annotations

import copy
import hashlib
import json

from .agent_transport import TransportError
from .calculation_author import correction, merge
from .calculation_expression import compile_basis
from .calculation_planner import repair_binding


class TechnicalStop(RuntimeError):
    """A failed technical check cannot be resolved by a user's business decision."""

    def __init__(self, reason):
        super().__init__("技术核查未完成。"+str(reason)[:460]+" 已保留进度，无需补充业务口径。")


class NeedEvidence(ValueError):
    """An unresolved question or a repeated proposal. No earlier stage is invalidated."""


class TrialFailure(NeedEvidence):
    """A reproducible defect in a proposal. Never use for uncertainty or provider errors."""

    def __init__(self, errors, state, *, owners=(), source_ids=(), identity=None):
        self.errors, self.state = errors, state
        self.owners, self.source_ids = tuple(owners), tuple(source_ids)
        self.signature = fingerprint(identity if identity is not None else [errors, state])
        super().__init__(f"实测未通过，已暂停发布。{str(errors[:3])[:460]}")


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def require_answer(x):
    if not isinstance(x, dict):
        raise NeedEvidence("模型未返回对象。")
    for name in ("question", "missing", "issues"):
        if x.get(name):
            raise NeedEvidence(str(x[name])[:600])
    return x


def trim_bindings(plan):
    """Read only columns referenced in the expressions, preserving original cell locations."""
    main = plan["population"]["dataset"]
    used = {main: set(plan["population"]["keys"]) - {"$row"}}

    def trace(e, table=None):
        if isinstance(e, list):
            for sub in e:
                trace(sub, table)
        if isinstance(e, dict):
            if "query" in e:
                q = e["query"]
                ds = q["dataset"]
                if ds in ("$project", "$population"):
                    ds = main
                used.setdefault(ds, set()).update(q["match"])
                for expr in q["match"].values():
                    trace(expr, table)
                trace(q.get("where"), ds)
                trace(q.get("value"), ds)
            elif set(e) == {"field"} and table:
                used.setdefault(table, set()).add(e["field"])
            else:
                for val in e.values():
                    trace(val, table)

    trace(plan["population"]["where"], main)
    trace(list(plan["metrics"].values()))
    trace(plan.get("checks", []))
    for ds, s in list(plan["tables"].items()):
        if ds not in used:
            del plan["tables"][ds]
            continue
        for part in s.get("parts", [s]):
            fields = part["fields"]
            if used[ds] and used[ds] <= set(fields):
                part["fields"] = {k: f for k, f in fields.items() if k in used[ds]}
    return plan


async def page_all(client, rid, view):
    offset = 0
    items = []
    count = None
    while offset is not None:
        p = await client.call("bonus_read", result_id=rid, view=view, offset=offset, limit=100)
        if (not isinstance(p,dict) or p.get("result_id") != rid or p.get("view") != view
                or type(p.get("count")) is not int or p["count"] < 0
                or not isinstance(p.get("items"),list) or len(p["items"]) > 100 or "next_offset" not in p):
            raise TechnicalStop(f"{view} 分页回执、行数或版本有误。")
        if count is None:
            count = p["count"]
        if p["count"] != count or offset+len(p["items"])>count:
            raise TechnicalStop(f"{view} 各页总行数不一致，未拼接不同结果。")
        items.extend(p["items"])
        offset = p["next_offset"]
        if offset is not None and (type(offset) is not int or offset != len(items) or not p["items"] or offset>=count):
            raise TechnicalStop("明细分页异常。")
    if p["count"] != len(items):
        raise TechnicalStop("明细不完整。")
    return items


async def run_basis(client, model, inv, bindings, sources, draft, save, *, attempts=8, protected=False, supervised=False):
    from .calculation_grain import guard_population

    attempted = set()
    failed = set()
    b = copy.deepcopy(bindings)
    d = copy.deepcopy(draft)
    for i in range(attempts):
        d = guard_population(b, d)
        key = fingerprint([b["tables"], d])
        if key in attempted:
            if supervised:
                raise TrialFailure([dict(problem="修订后取数和算式未改变", error=error)],
                                   {"table": b["primary"]}, identity=["unchanged", key])
            raise NeedEvidence("同一方案已失败，缺少实质修订。")
        attempted.add(key)
        save("current", dict(bindings=b, draft=d))
        try:
            plan = trim_bindings(compile_basis(inv["scope"]["period"], b, sources, d))
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            error = dict(kind="compile", message=type(exc).__name__ + " " + str(exc)[:520])
        else:
            save("plan", plan)
            try:
                result = await client.call("bonus_calculate", plan=plan)
            except TransportError as exc:
                if not exc.tool_error:
                    raise
                result = dict(status="invalid", error=dict(kind="compile", message=str(exc)[:520]))
            if (
                result.get("status") == "calculated"
                and result.get("stage") == "basis"
                and result.get("result_id")
            ):
                save("basis", result)
                return result, plan, b, d
            if result.get("status") != "invalid":
                raise NeedEvidence("没有可核对的计算回执。")
            error = result["error"]
        save(f"failure-{i}", error)
        if supervised and (protected or i + 1 == attempts) and error.get("kind") in ("compile", "data", "evaluation"):
            from .calculation_semantics import Mismatch
            # Escalate only a calculator diagnostic. Provider, approval, and
            # business uncertainty are never classified as formula failures.
            mid = error.get("metric")
            local = {k: entry[:2] for k, entry in d["metrics"].items() if mid in (k, entry[0])}
            raise Mismatch([dict(problem=str(error)[:550])], local)
        if protected:
            details = error.get("details") or {}
            if details.get("failure_code") == "numeric_null":
                where = error.get("location") or f"对象 {error.get('key')}"
                missing = "、".join(details.get("null_metrics", [])) or "参与计算的数值"
                raise NeedEvidence(
                    f"{where} 计算「{error.get('metric')}」时，「{missing}」没有值。"
                    "请核对该行原值和对应的分类、费率或关联条件。系统未把空值按零处理。"
                )
            raise NeedEvidence("原件已绑定，不能通过重写无关公式解决。" + str(error)[:480])
        if i + 1 == attempts:
            break
        if error.get("kind") == "data" and error.get("table") and "列无法使用" in error["message"]:
            b = await repair_binding(model, inv, b, sources, error, save=save)
            continue
        mark = fingerprint(error)
        patch = require_answer(await correction(model, inv, b, d, error, review=mark in failed or i >= 2))
        failed.add(mark)
        save(f"repair-{i}", patch)
        if "binding_error" in patch:
            b = await repair_binding(model, inv, b, sources, patch, save=save)
        else:
            d = merge(d, patch)
    raise NeedEvidence(f"试算仍有错误。{str(error)[:420]}")
