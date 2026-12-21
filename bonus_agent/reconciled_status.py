"""Prove a printed hold list equivalent to complete original order states.

The listing is an efficient executable index only after reconciliation with
the independent details for each current object. It does not establish a
closed-list policy for any other period or batch.
"""
from collections import Counter, defaultdict
from decimal import Decimal
import re

from openpyxl.utils import get_column_letter
from bonus_core.engine.adaptive import ProgramError

from bonus_agent.adaptive_rules import normalized
from bonus_agent.commission_segments import partition_history_where
from bonus_agent.recovery import fingerprint


VERSION = "reconciled_order_state_v1"
PREFIX = "source_freeze_list:" + VERSION + ":"


def _source(cat, data, ds):
    if len(data.get("sources", ())) != 1:
        return None
    src = data["sources"][0]
    if (not {"sheet", "header_row", "columns"} <= set(src)
            or set(src) - {"sheet", "header_row", "columns", "start_row", "end_row"}):
        return None
    sheet = cat.sheet(src)
    h = src["header_row"]
    if (not 1 <= h <= len(sheet.rows) or sheet.merges or src.get("start_row", h + 1) != h + 1
            or src.get("end_row", len(sheet.rows)) != len(sheet.rows)
            or len(ds.rows) != len(sheet.rows) - h):
        return None
    # Never assume row order after dropping a blank, duplicate or subtotal.
    if any(row.source != f"{sheet.file}/{sheet.name}!{i}" for i, row in enumerate(ds.rows, h + 1)):
        return None
    return sheet, [normalized(v) if v is not None else "" for v in sheet.rows[h-1]], sheet.rows[h:]


def _amount_header(label):
    return label.removeprefix("求和项:")


def _activity(cat, scope, rules, program):
    from bonus_agent.adaptive_compiler import _physical_field_names
    pop = scope["population"]
    ds = scope["datasets"][pop["dataset"]]
    fields = ds["fields"]
    where = partition_history_where(pop, fields, program.period.label)
    names = _physical_field_names(cat, ds)
    money = [k for k, v in fields.items() if v["kind"] == "money" and v.get("unit", "raw") == "raw"
             and len(names[k]) == 1 and where == {"op": "ne", "args": [{"field": k}, 0]}]
    months = [k for k in pop["keys"] if fields[k]["kind"] == "month"]
    if len(money) != 1 or len(months) != 1:
        return None
    field = money[0]
    header = _amount_header(next(iter(names[field])))
    subject = re.sub(r"\(本位币\)$", "", header)
    if not subject.endswith("金额"):
        return None
    evidence = [rid for rid in pop.get("rules", ()) if rid in fields[field].get("rules", [])
                and rules.get(rid, {}).get("phase") == "scope_mapping"
                and re.fullmatch(r"(?:[^|。;]+[|])?" + re.escape(subject) + r"为0,?不(?:计算|计入|计)[。.]?",
                                 normalized(rules[rid]["quote"]))]
    if not evidence:
        return None
    groups = program.prepare_population()[0]
    if not groups:
        return None
    if any(row.values.get(field) is None for rows in groups.values() for row in rows):
        return None
    totals = {key: sum((Decimal(str(row.values[field])) for row in rows), Decimal(0))
              for key, rows in groups.items()}
    return {"titles": names, "header": header, "totals": totals,
            "month": pop["keys"].index(months[0]), "exclusions": sorted(evidence)}


def _details(cat, scope, data, source, activity, token):
    from bonus_agent.adaptive_compiler import _physical_field_names
    _, headers, _ = source
    status_cols = [j for j, v in enumerate(headers) if v in {token + "状态", token + "情况"}]
    amounts = [j for j, v in enumerate(headers) if v == activity["header"]]
    if len(amounts) != 1 or len(status_cols) != 1:
        return None
    amount, status = amounts[0], status_cols[0]
    names = _physical_field_names(cat, data)
    pop = scope["population"]
    main = scope["datasets"][pop["dataset"]]["fields"]
    keys = []
    for k in pop["keys"]:
        candidates = [field for field, spec in data["fields"].items()
                      if (spec["kind"] == main[k]["kind"] or {spec["kind"], main[k]["kind"]} <= {"text", "id"})
                      and names[field] and names[field] == activity["titles"][k]]
        if len(candidates) != 1 or candidates[0] in keys:
            return None
        keys.append(candidates[0])
    return keys, amount, status


def _observed(rows, raw, keys, amount, status, token, activity, window):
    sums, amounts = defaultdict(Decimal), defaultdict(Decimal)
    states = defaultdict(set)
    examples = {}
    counts = Counter()
    paid, unpaid = "已" + token, "未" + token
    for record, cells in zip(rows, raw, strict=True):
        key = tuple(record.values[f] for f in keys)
        selected = window.contains(key[activity["month"]])
        if selected is None:
            return None
        if not selected:
            continue
        if len(cells) <= max(amount, status) or type(cells[amount]) not in (int, float, Decimal):
            return None
        value = Decimal(str(cells[amount]))
        if not value.is_finite():
            return None
        if not value:
            counts["zero_excluded"] += 1
            continue
        label = normalized(cells[status])
        if label not in (paid, unpaid):
            return None
        sums[key] += value
        states[key].add(label)
        if key not in examples or label == unpaid:
            examples[key] = record.source
        counts[label] += 1
        if label == unpaid:
            amounts[key] += value
    if set(sums) != set(activity["totals"]) or any(not _same(v, activity["totals"][k]) for k, v in sums.items()):
        return None
    return amounts, examples, {"rows": dict(counts), "objects": len(sums),
                     "mixed_objects": sum(len(v) > 1 for v in states.values()),
                     "status_column": get_column_letter(status + 1), "amount_column": get_column_letter(amount + 1),
                     "amount_rule_ids": activity["exclusions"],
                     "state_digest": fingerprint(sorted([(k, sorted(v), str(sums[k])) for k, v in states.items()], key=str))}


def _same(x, y):
    # Spreadsheet storage noise only. Do not round the money being paid.
    from decimal import ROUND_HALF_UP
    cent = Decimal("0.01")
    return abs(x-y) <= Decimal("0.000001") and x.quantize(cent, rounding=ROUND_HALF_UP) == y.quantize(cent, rounding=ROUND_HALF_UP)


def _list(cat, scope, data, source, rows, token, activity, window, rules):
    from bonus_agent.adaptive_compiler import _complete_object_match
    sheet, headers, raw = source
    match = _complete_object_match(cat, scope, data)
    if not match:
        return None
    unpaid = "未" + token
    if headers.count(unpaid) != 1:
        return None
    state = headers.index(unpaid)
    values = [i for i, v in enumerate(headers) if _amount_header(v) == activity["header"]]
    if len(values) != 1:
        return None
    value = values[0]

    def at_header(rule):
        label = normalized(rule["quote"])
        if headers.count(label) != 1:
            return False
        col = get_column_letter(headers.index(label) + 1)
        return rule["source"].get("where") == f"{sheet.name}!{col}{data['sources'][0]['header_row']}"

    printed = {rid: r["quote"] for rid, r in rules.items()
               if r.get("phase") == "hold_policy" and r.get("source", {}).get("file") == sheet.file
               and at_header(r)
               and re.fullmatch(r"(?:项目|订单|合同)存在" + re.escape(unpaid) +
                                r",整个(?:项目|订单|合同)冻结(?:奖金|提成|奖励)(?:发放)?[。.]?", normalized(r["quote"]))}
    if len(printed) != 1:
        return None
    inverse = {selector["key"]: field for field, selector in match.items()}
    members = {}
    for record, cells in zip(rows, raw, strict=True):
        key = tuple(record.values[inverse[k]] for k in scope["population"]["keys"])
        selected = window.contains(key[activity["month"]])
        if selected is None:
            return None
        if not selected:
            continue
        if key in members or len(cells) <= max(state, value) or type(cells[value]) not in (int, float, Decimal):
            return None
        if normalized(cells[state]) not in (unpaid, "尾款未到期," + unpaid):
            return None
        members[key] = Decimal(str(cells[value]))
        if not members[key].is_finite():
            return None
    return match, printed, members


def reconciled_condition(cat, scope, datasets, rules, program):
    """Return evidence only for a unique, complete, mutually corroborated pair."""
    pairs = [(rid, r["paired_formula"]) for rid, r in rules.items() if r.get("phase") == "hold_policy"
             and r.get("paired_formula") and r["paired_formula"].get("condition_token") in ("回款", "付款", "支付")]
    if len(pairs) != 1 or not program.period:
        return None
    rid, pair = pairs[0]
    token = pair["condition_token"]
    from bonus_agent.adaptive_rules import literal_branch_pair
    from bonus_agent.withheld_branches import _supporting_rule
    if pair != literal_branch_pair(rules[rid]["quote"]):
        return None
    conditions = pair["conditions"]
    indices = [i for i, v in enumerate(conditions) if v.endswith("存在未" + token)]
    if (len(indices) != 1 or not conditions[1-indices[0]].endswith("全部已" + token)
            or not re.fullmatch(r"\w*(?:冻结|暂扣)(?:金额|额|提成|奖金)", pair["target"])):
        return None
    # Do not infer policy by blacklisting a few ways of saying "exception".
    # A second payment instruction must be accounted for, even if its words
    # never mention "exemption". Simple release notes are independent.
    for other, rule in rules.items():
        if other == rid:
            continue
        quote = normalized(rule["quote"])
        if (re.search(r"回款|付款|支付|欠款|尾款", quote)
                or (re.search(r"清单|名单", quote) and (rule.get("phase") != "roster"
                    or re.search(r"冻结|暂扣|扣发|免扣|缓发|不发", quote)))
                or (rule.get("phase") == "hold_policy" and not rule.get("formula"))):
            if not _supporting_rule(quote, token):
                return None
    # The two complementary states must describe the same object as the
    # printed instruction. Customer-wide conditions cannot use contract keys.
    active = conditions[indices[0]].removesuffix("存在未" + token)
    if active != conditions[1-indices[0]].removesuffix("全部已" + token):
        return None
    obj = active.removesuffix("订单") if active != "订单" else active
    if obj not in ("项目", "订单", "合同"):
        return None
    activity = _activity(cat, scope, rules, program)
    if not activity:
        return None
    # The ledger itself can be missing a month. Scope the cross-check by the
    # requested period, never by the months that happened to survive in it.
    pop = scope["population"]
    titles = {title for k in pop["keys"] for title in activity["titles"][k]}
    if (not titles.intersection({obj + suffix for suffix in ("", "号", "编号", "编码", "代码")})
            and not any(re.search(r"归为(?:一个|同一)" + obj, normalized(rules[r]["quote"]))
                        for r in pop.get("rules", ()) if r in rules)):
        return None
    primary = scope["datasets"][pop["dataset"]]
    headers = {normalized(value) for s in primary["sources"] for value in cat.sheet(s).header_values(s)
               if value is not None}
    if {token, token + "状态", token + "情况", "是否" + token, token + "标记", token + "标识"} & headers:
        return None
    window = program.period
    details, lists = [], []
    for name, spec in datasets.items():
        if name == scope["population"]["dataset"]:
            continue
        ds = program.inputs.datasets.get(name)
        if ds is None:
            return None
        source = _source(cat, spec, ds)
        if not source:
            continue
        if spec["grain"]["kind"] == "detail":
            columns = _details(cat, scope, spec, source, activity, token)
            if columns:
                details.append((name, ds.rows, source[2], columns))
        else:
            entry = _list(cat, scope, spec, source, ds.rows, token, activity, window, rules)
            if entry:
                lists.append((name, *entry))
    if len(details) != 1 or len(lists) != 1:
        return None
    name, match, printed, members = lists[0]
    if not normalized(next(iter(printed.values()))).startswith(f"{obj}存在未{token},整个{obj}冻结"):
        return None
    detail, rows, cells, columns = details[0]
    observed = _observed(rows, cells, *columns, token, activity, window)
    if not observed:
        return None
    totals, examples, evidence = observed
    if set(totals) != set(members):
        key = min(set(totals) ^ set(members), key=str)
        detail_sheet = cat.sheet(datasets[detail]["sources"][0])
        list_sheet = cat.sheet(datasets[name]["sources"][0])
        example = examples.get(key, "")
        statement = ("明细中有未" + token + "记录，清单里找不到这个项目" if key in totals else
                     "清单列出了这个项目，明细里却没有对应的未" + token + "记录")
        where = "第" + example.rsplit("!", 1)[1] + "行" if example else ""
        raise ProgramError(f"《{detail_sheet.file}》{detail_sheet.name}{where} 与《{list_sheet.file}》{list_sheet.name} 对不上。"
                           f"例如 {' / '.join(map(str, key))}，{statement}。请核对两个表的截止日期及该项目的状态。",
                           owner="reference_mapping", kind="material", rules=[rid, *printed],
                           details={"failure_code": "paired_membership_conflict", "actual_material_conflict": True,
                                    "actual_membership_evidence": {"different_examples": [{"key": list(key),
                                      "in_authorized_list": key in members, "incomplete_source_status": key in totals,
                                      "detail_source": example}], "difference_count": len(set(totals) ^ set(members)),
                                      "detail": detail, "dataset": name, "status_evidence": evidence}})
    if any(not _same(v, totals[k]) for k, v in members.items()):
        return None
    proof = {"version": VERSION, "rule": rid, "object": obj, "dataset": name, "detail": detail,
             "status_evidence": evidence, "full_match": match, "worksheet_rules": printed,
             "matched": len(members), "incomplete_index": indices[0],
             "list_digest": fingerprint(sorted([(k, str(v)) for k, v in members.items()], key=str))}
    mid = PREFIX + fingerprint(proof)[:20]
    query = {"query": {"dataset": name, "aggregate": "count", "match": match, "empty": "zero", "nulls": "ignore"}}
    metric = {"label": conditions[indices[0]] + "（逐项核对原始状态及清单）", "type": "bool",
              "expr": {"op": "gt", "args": [query, 0]}, "rules": list(printed), "owner": "coefficient_policy"}
    return mid, metric, proof


def verify_saved(saved, stage, adjustments, actual):
    """Require bidirectional equality, including a proof that disappeared."""
    old = {k: v for k, v in stage.items() if k.startswith(PREFIX)}
    fresh = {k: v for k, v in adjustments.items() if k.startswith(PREFIX)}
    if (old != fresh or ("reconciled_order_status" in saved) != bool(fresh)
            or saved.get("reconciled_order_status") != actual):
        raise ProgramError("原件状态、项目列或清单已改变，无法还原本批原来的冻结判断，请重新核对相关表。",
                           owner="reference_mapping", kind="coverage",
                           details={"failure_code": "reconciled_status_changed"})


def paired_contract(cat, scope, datasets, metrics, rules, program, pairs):
    """Re-derive evidence before the source formula can use the Boolean."""
    supplied = {k: v for k, v in metrics.items() if k.startswith(PREFIX)}
    if not supplied or not pairs:
        return {}
    actual = reconciled_condition(cat, scope, datasets, rules, program)
    if not actual or supplied != {actual[0]: actual[1]}:
        raise ProgramError("冻结标记无法由本批订单状态和清单重新证明，请核对原件、项目键和金额。",
                           owner="reference_mapping", kind="coverage",
                           details={"failure_code": "reconciled_status_changed"})
    mid, metric, proof = actual
    rid = proof["rule"]
    if rid not in pairs:
        return {}
    if pairs[rid] != rules[rid]["paired_formula"]:
        raise ProgramError("冻结条件与原文不一致，请按原文重新绑定。", owner="hold_policy", kind="coverage")
    return {rid: {"rule_id": rid, "dataset": proof["dataset"], "complete_physical_match": proof["full_match"],
                  "incomplete_condition_index": proof["incomplete_index"], "source_conditions": pairs[rid]["conditions"],
                  "metric_candidates": {mid: {"expr": metric["expr"], "rules": metric["rules"]}},
                  "worksheet_rules": proof["worksheet_rules"], "authority_rules": {rid: rules[rid]["quote"]},
                  "authority_proved": True, "closed_list_explicit": False, "source_status_objectwise_agrees": True,
                  "actual_objects": proof["status_evidence"]["objects"], "matched_objects": proof["matched"],
                  "reconciled_detail": proof, "meaning": "按本批明细逐项核对了状态和金额。存在未完成记录的项目与清单一致，使用已核验的布尔指标作为判断条件。"}}
