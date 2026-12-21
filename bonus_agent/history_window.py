"""Recognize a complete year-to-object-month instruction before generating a metric.

This is an optional, narrow compiler for source-backed averages. If a clause
has another time basis, exceptions or competing definitions, the normal rule
author and reviewer still own it. An unrecognized window stays unresolved.
"""
from __future__ import annotations

from dataclasses import dataclass
import re

from bonus_agent.adaptive_rules import normalized


VERSION = "explicit_month_denominator_v1"
ACTIVE = "active"
CALENDAR = "calendar"


@dataclass(frozen=True)
class Window:
    denominator: str
    subject: str | None
    amount_basis: str | None = None


_MONTH_RANGE = (
    r"(?:本年|当年)(?:1|一)月(?:累计)?(?:到|至)"
    r"(?:(?:各|每个)?(?:项目|订单|合同|主对象|对象)(?:所属)?月份?|本月|当月|核算月)"
    r"(?:\(含当月\))?"
)
# The first form states the sum. The second describes the cumulative
# amount in the title. Never treat a date substring as a starting month.
_TITLE = r"(?:该)?(?P<title>\w{1,24}?)?(?:月平均|月均)出货(?:金额|额)?"
_SUM = re.compile(_TITLE + r"[:=按]?(?:该)?(?P<group>\w{1,24}?)?" + _MONTH_RANGE
                  + r"的?出货金额(?:合计|总和|之和)(?:/|除以)(?P<divisor>.+)")
_CUMULATIVE = re.compile(_TITLE + r"(?:按(?:现行|本次|本批|原有|原)?规则)?从" + _MONTH_RANGE
                         + r",(?:再)?除(?:以)?(?P<divisor>.+)")
_ACTIVE = re.compile(r"(?:(?:该)?(?P<subject>\w{1,24}?))?实际有出货的?(?:不同)?月份数")
_LOCAL_SALES = re.compile(r"出货金额(?:用|取|采用|使用)(?:实际)?销售(?:金额|额)\(本位币\)")
# A request to check a list of dimensions does not set a denominator.
# Do not suppress the rest of the clause, including any actual exception.
_AUDIT_LIST = re.compile(r"(?:核对|核验|检查)(?:各项?)?(?:指标)?的?分子[、,]分母"
                         r"(?=[、,。;]|$)")
_CALENDAR = re.compile(
    r"(?:(?:本年|当年)截至(?:本月|当月|核算月|项目月)的?)?自然月份?数"
    r"(?:\(含无出货月份\)|,不按实际有出货的?月份数)?"
)
_OVERRIDE = re.compile(r"分母|自然月份?数|实际有出货.{0,24}月份数|不足.{0,10}月|至少.{0,10}月|月均.{0,12}(?:例外|调整|修订)")
_UNSAFE = re.compile(r"不|未|无|以外|假设|旧版|例如|示例|举例|若|按|前提|暂定|除外|仅|当年|本年|去年|上年|(?:\d|[一二三四五六七八九十])月")


def divisor(text, *, group=None):
    """Match the *entire* denominator, including any stated exclusion."""
    if _CALENDAR.fullmatch(text):
        return Window(CALENDAR, group)
    match = _ACTIVE.fullmatch(text)
    if not match:
        return None
    subject = match["subject"]
    if subject and _UNSAFE.search(subject):
        return None
    if group and subject and not re.fullmatch(re.escape(subject) + r"(?:(?:简称|名称|代码|编码|编号)\d*)?", group):
        return None
    return Window(ACTIVE, group or subject)


def prohibition(quote):
    q = re.sub(r"^(?:[-*]|\d+[.、)])", "", normalized(quote)).rstrip("。;；.")
    return bool(re.fullmatch(
        r"(?:不得|不能|不允许|严禁)(?:用|以|采用)(?:整个(?:\d{4}年)?\d{1,2}(?:[-~至到]\d{1,2})?月|整段期间|全期|全年|整个核算期间)"
        r"(?:月)?平均(?:出货|金额|值)?(?:替代|代替)(?:各)?(?:项目|订单|合同|主对象|对象)(?:所属)?(?:月份|月)(?:的?(?:月)?平均(?:出货|金额|值)?)?", q))


def definition(quote):
    """Only a complete statement plus an optional linked prohibition."""
    q = re.sub(r"^(?:[-*]|\d+[.、)])", "", normalized(quote)).rstrip("。;；.")
    parts = [x for x in re.split(r"[。;；]+", q) if x]
    if not parts:
        return None
    # A statement naming the amount is operative. Carry it into physical
    # binding so the explanation cannot silently change the currency.
    basis = None
    for part in parts[1:]:
        if prohibition(part):
            continue
        if basis or not _LOCAL_SALES.fullmatch(part):
            return None
        basis = "local_sales"
    match = _SUM.fullmatch(parts[0]) or _CUMULATIVE.fullmatch(parts[0])
    if not match:
        return None
    groups = {match.groupdict().get(k) for k in ("title", "group")} - {None}
    if len(groups) > 1 or any(_UNSAFE.search(x) for x in groups):
        return None
    tail = match["divisor"]
    active = re.sub(r"\((?:不是|非|不按)(?:期间总月数|自然月份?数)\)$", "", tail)
    window = divisor(active, group=next(iter(groups), None))
    if not window or (active != tail and window.denominator != ACTIVE):
        return None
    return Window(window.denominator, window.subject, basis)


def resolve(rules):
    """Plan one unambiguous definition, never orphaning a split exception."""
    matched = {}
    for rid, rule in rules.items():
        if rule.get("phase") != "coefficient_policy" or rule.get("formula") or rule.get("kind") == "output":
            continue
        item = definition(rule["quote"])
        if item:
            matched[rid] = item
    if not matched:
        return None
    modes = {m.denominator for m in matched.values()}
    subjects = {m.subject for m in matched.values()} - {None}
    amounts = {m.amount_basis for m in matched.values()} - {None}
    if len(modes) != 1 or len(subjects) > 1 or len(amounts) > 1:
        return None
    units = {rules[rid].get("unit") for rid in matched} - {None}
    for rid, rule in rules.items():
        if rid in matched:
            continue
        text = normalized(rule["quote"])
        if rule.get("kind") == "validation":
            text = _AUDIT_LIST.sub("", text)
        if (rule.get("unit") in units or re.search(r"月平均|月均", text)) and _OVERRIDE.search(text) and not prohibition(text):
            return None
    return list(matched), Window(modes.pop(), next(iter(subjects), None), next(iter(amounts), None))


def expression(shared, amount, month, mode):
    from copy import deepcopy

    total = {"query": {**shared, "aggregate": "sum", "value": {"field": amount}}}
    if mode == CALENDAR:
        # History always starts in January. Never use the batch's end month.
        denominator = {"op": "month", "args": [{"key": month}]}
    elif mode == ACTIVE:
        denominator = {"query": {**deepcopy(shared), "aggregate": "count_distinct", "value": {"field": month}}}
    else:
        raise ValueError("月均分母必须由当前条款明确指定。")
    return {"op": "div", "args": [total, denominator]}


def verify_replayed_metrics(parts, expected):
    """A stale generated formula must not survive a withdrawn or changed policy."""
    from bonus_core.engine.adaptive import ProgramError

    actual = {}
    for owner in ("project_policy", "coefficient_policy", "hold_policy"):
        for key, value in parts.get(owner, {}).get("metrics", {}).items():
            if key.startswith("source_period_average:"):
                actual[owner, key] = value
    required = {(metric["owner"], key): metric for key, metric in expected.items()}
    if required != actual:
        owner, key = next(address for address in sorted(set(actual) | set(required))
                          if actual.get(address) != required.get(address))
        metric = required.get((owner, key)) or actual.get((owner, key)) or {}
        raise ProgramError("原先的月均公式与当前规则不一致。请核对起止月、分组、金额列及分母是否按实际出货月或自然月计算。",
                           owner=owner, kind="coverage", rules=metric.get("rules", []),
                           details={"failure_code": "source_history_definition_changed", "metric": key,
                                    "expected": required.get((owner, key)), "saved": actual.get((owner, key))})
