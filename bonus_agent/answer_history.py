"""Recover an explicit average split across reviewed calculation and source clauses."""
from __future__ import annotations

import re
import unicodedata

from bonus_agent.explicit_source_binding import physical_answer_evidence
from bonus_agent.history_window import CALENDAR, divisor


def _text(s):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s)).removesuffix("。")


# Require both the exact period and the denominator. A header containing
# "月均" or a single number of months is not enough to select this operation.
_WINDOW = re.compile(
    r"按(?P<group>\w{1,32})汇总(?:本年|当年)(?:1|一)月(?:至|到)(?:核算|本|所属|项目|订单)月"
    r"(?:\(含当月\))?的(?P<currency>本位币)?(?:实际)?(?P<amount>销售额|销售金额|出货额|出货金额)"
    r",除以(?P<divisor>.+)"
)


def _eligible(unit, source, rules, sentences):
    """Never stitch clauses across questions or use a selected substring."""
    for rid, rule in rules.items():
        if rule.get("unit") != unit:
            continue
        quote = _text(rule.get("quote", ""))
        if (rule.get("id") == rid and rule.get("source") == source
                and not rule.get("formula") and rule.get("kind") in ("table", "policy")
                and sentences.count(quote) == 1):
            yield rid, rule, quote


def answered_history_axes(cat, scope, rules):
    """Bind only the approved, named primary source. Leave all other cases to review."""
    if not any(rid.startswith("Rans_") and "除以" in r.get("quote", "") for rid, r in rules.items()):
        return None
    proofs = physical_answer_evidence(cat, scope, rules)
    pop = scope["population"]
    fields = scope["datasets"][pop["dataset"]]["fields"]
    months = [k for k in pop["keys"] if fields[k]["kind"] == "month"]
    if len(months) != 1:
        return None
    month = months[0]
    results = []
    for binding, proof in proofs.items():
        cited = proof["fields"]
        if month not in cited or len(cited) != 3 or any(
                x["heading"] != x["label"] or x.get("direct_witness") for x in cited.values()):
            continue
        unit = rules[binding]["unit"]
        text = cat.blocks[unit]["text"]
        if re.search(r"例外|除外|除非|如果|若|忽略|不要|不可|不能|不按|不含|更正|改为|改用|或者|备选|仅限|作废", text):
            continue
        sentences = [_text(x) for x in text.split("。") if x.strip()]
        clauses = list(_eligible(unit, rules[binding]["source"], rules, sentences))
        windows = [(rid, r, m) for rid, r, quote in clauses if (m := _WINDOW.fullmatch(quote))]
        zeros = [rid for rid, r, quote in clauses if r.get("phase") == "scope_mapping"
                 and r.get("operation") == "population" and rid in pop["rules"]
                 and re.fullmatch(r"金额为(?:0|零)的行(?:不计|排除)", quote)]
        if len(windows) != 1 or len(zeros) != 1:
            continue
        rid, rule, match = windows[0]
        owner = rule["phase"]
        mode = divisor(match["divisor"], group=match["group"])
        if (owner not in ("project_policy", "coefficient_policy") or not mode
                or rule.get("operation") not in ("calculation", "adjustment")
                or (mode.denominator != CALENDAR and not match["divisor"].startswith("该"))):
            continue
        # Do not cherry-pick one operative sentence when the rest of the
        # same answer changes the denominator, source or eligibility.
        known = {_text(rules[k]["quote"]) for k in (binding, rid, zeros[0])}
        extra = set(sentences) - known - {"", "其他指定窗口"}
        group_name = re.escape(match["group"])
        allowed = (r"(?:[\w、]+口径核对,)?[\w、]+(?:均用|使用|均使用)" + group_name + r"的月平均(?:出货)?金额",
                   r"该表已包含(\d{1,2})月,不再叠加\1月\w+",
                   r"当月\w+达成率仍用当月实际(?:销售额|出货金额)")
        if any(not any(re.fullmatch(pattern, s) for pattern in allowed) for s in extra):
            continue
        groups = [k for k in cited if k in pop["keys"] and k != month
                  and fields[k]["kind"] in ("text", "id") and _text(cited[k]["heading"]) == match["group"]]
        if len(groups) != 1:
            continue
        group = groups[0]
        amount, = set(cited) - {group, month}
        field = fields[amount]
        heading = _text(cited[amount]["heading"]).removeprefix("求和项:")
        if (amount in pop["keys"] or field["kind"] != "money" or field.get("unit", "raw") != "raw"
                or any(fields[k].get("nullable", True) for k in cited)
                or zeros[0] not in field.get("rules", [])):
            continue
        label = match["amount"].replace("金额", "额")
        if heading.replace("金额", "额") != label + ("(本位币)" if match["currency"] else ""):
            continue
        # Only the mathematical definition is discharged here. The consumer
        # clauses (e.g. inventory and receivables) must still prove actual use.
        results.append({"month": month, "group": group, "amount": amount, "definition_rules": [rid],
                        **({"denominator": CALENDAR} if mode.denominator == CALENDAR else {}),
                        "answer_binding": {"rule": binding, "exclude_zero": zeros[0], "owner": owner}})
    return results[0] if len(results) == 1 else None
