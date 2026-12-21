"""Report the two causes of ONE explicitly conditional withheld amount.

This projection never selects a predicate, percentage or rounding policy.
Existing source formulas, physical-condition checks and funding conservation
remain mandatory. Versioned projections are re-derived at replay.
"""
from __future__ import annotations

from copy import deepcopy
import re

from bonus_agent.adaptive_rules import literal_branch_pair, normalized, parse_literal_formula, verify_paired_literal
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError

VERSION = "source_withheld_branches_v1"


def _supporting_rule(quote, token):
    # Additional priorities, allocations or exceptions require their own
    # funding policy. Only general full holds and future releases qualify.
    text = normalized(quote).rstrip("。.")
    return bool(
        re.fullmatch(r"(?:项目|订单|合同)存在未" + re.escape(token) +
                     r",(?:整个|整笔|全部)(?:项目|订单|合同)冻结(?:奖金|提成|奖励)(?:发放|支付)?", text)
        or re.fullmatch(r"当[^,。;]{1,80},(?:会)?把(?:之前|此前|往期)暂(?:时)?未发放的(?:提成|奖金)(?:发放|补发)", text)
        or re.fullmatch(r"如果有(?:奖金|提成)暂缓发放,以[^,。;]{1,20}为单位依据[^,。;]{1,30}情况做(?:奖金|提成)补发", text)
    )


def _eligible(rules):
    obligations = {k: r for k, r in rules.items() if r.get("phase") == "hold_policy"}
    formulas = {k: r for k, r in obligations.items() if r.get("formula")}
    pairs = [(k, r["paired_formula"]) for k, r in formulas.items() if r.get("paired_formula")]
    if len(pairs) != 1 or len(formulas) != 3:
        return None
    rid, pair = pairs[0]
    if (not pair.get("condition_token") or pair != literal_branch_pair(formulas[rid]["quote"])
            or not re.fullmatch(r"\w*(?:冻结|暂扣)(?:金额|额|提成|奖金)", pair["target"])
            or any(not _supporting_rule(r["quote"], pair["condition_token"])
                   for k, r in obligations.items() if k not in formulas)
            or any(re.search(r"(?:冻结|暂扣|扣减).{0,32}(?:分类|顺序|优先|分开|分别|先扣|先算|剩余|余额|拆分|分列)"
                             r"|(?:先算|先扣|先计算|分开|分列|区分|分别|拆分|单列|优先).{0,32}(?:冻结|暂扣|扣减)",
                             normalized(r["quote"])) for k, r in rules.items() if k not in formulas)):
        return None
    return rid, pair, formulas


def witnessed_bindings(cat, scope, datasets, combined, rules, period):
    """Repeat the actual physical check on a copy, without rewriting a receipt."""
    from bonus_agent.adaptive_compiler import _compile_prefix
    from bonus_agent.adaptive_paired_category import actual_paired_source_contracts

    eligible = _eligible(rules)
    bindings = combined["formula_bindings"]
    if not eligible:
        return bindings
    rid, pair, _ = eligible
    if (rid not in bindings or bindings[rid].get("path")
            or bindings[rid].get("target") not in combined["metrics"]):
        return bindings
    probe = _compile_prefix(cat, datasets, scope["population"], combined, period, calculate=False,
                            owner="hold_policy")
    metrics = combined["metrics"]
    proofs = actual_paired_source_contracts(cat, scope, datasets, metrics, {rid: pair}, rules, probe,
                                            include_linked_metric_authority=True, registered_list_membership=True)
    checked = deepcopy(bindings[rid])
    verify_paired_literal(pair, checked, metrics[checked["target"]]["expr"], metrics, rules,
                          probe.inputs.parameters, rule_id=rid, physical_condition=proofs.get(rid))
    return {**bindings, rid: checked}


def _projection(metrics, bindings, rules, funding):
    total, net = funding.get("total"), funding.get("payable")
    if not isinstance(total, str) or not isinstance(net, str) or total == net:
        return None
    eligible = _eligible(rules)
    if not eligible:
        return None
    rid, pair, formulas = eligible
    if any(not isinstance(bindings.get(k), dict) or bindings[k].get("path") for k in formulas):
        return None
    binding = bindings[rid]
    hold = binding.get("target")
    if (not isinstance(hold, str) or hold in (net, total, funding.get("alloc"))
            or any(not isinstance(bindings[k].get("target"), str) for k in formulas)
            or {bindings[k]["target"] for k in formulas} != {total, net, hold}):
        return None
    if any(metrics.get(k, {}).get("type") != "number" for k in (total, net, hold)):
        return None
    ref = {"ref": hold}
    subtraction = {"op": "sub", "args": [{"ref": total}, ref]}
    net_rule = next(k for k in formulas if bindings[k]["target"] == net)
    if metrics[net]["expr"] != subtraction:
        return None
    if parse_literal_formula(formulas[net_rule]["formula"], bindings[net_rule]["symbols"]) != subtraction:
        return None
    conditional = metrics[hold]["expr"]
    condition = binding.get("paired_condition")
    if (not isinstance(conditional, dict) or conditional.get("op") != "if" or len(conditional["args"]) != 3
            or not isinstance(condition, dict) or condition.get("predicate") != conditional["args"][0]):
        return None
    order = [condition.get("true_source_condition"), condition.get("false_source_condition")]
    if order != pair["conditions"] and order[::-1] != pair["conditions"]:
        return None
    # Require the literal incomplete branch to freeze the entire gross.
    # The ordinary paired-formula validator also verifies the other branch,
    # predicate orientation, provenance and any alternative boolean syntax.
    incomplete = [i for i, label in enumerate(order) if label.endswith("存在未" + pair["condition_token"])]
    if len(incomplete) != 1 or conditional["args"][1 + incomplete[0]] != {"ref": total}:
        return None
    prefix = "source_withheld_branch:" + fingerprint({"id": rid, "amount": hold, "condition": condition})[:16]
    outputs, labels = {}, {}
    for i, label in enumerate(order):
        mid = f"{prefix}:{i}"
        labels[mid] = f"{label} · {pair['target']}"
        outputs[mid] = {"label": labels[mid], "type": "number", "owner": "hold_policy", "rules": [rid],
                        "expr": {"op": "if", "args": [deepcopy(condition["predicate"]),
                                                        ref if i == 0 else 0, 0 if i == 0 else ref]}}
    return {"version": VERSION, "rule": rid, "source": hold, "outputs": labels}, outputs


def project_withheld_branches(plan, bindings, rules, local_metrics):
    """Return no projection for any unproven or independently allocated offsets."""
    funding, metrics = plan["funding"], plan["metrics"]
    dest = funding.get("destinations")
    if not isinstance(dest, dict) or not all(isinstance(v, str) for v in dest.values()):
        return None
    built = _projection(metrics, bindings, rules, funding)
    if not built:
        return None
    proof, outputs = built
    if any(k.startswith("source_withheld_branch:") for k in metrics):
        return None
    if dest and set(dest) != {proof["source"]}:
        # Never silently replace independently declared categories. Even
        # equal sums can put amounts in the wrong branch. A combined amount
        # is the unambiguous representation of this specific source formula.
        from bonus_agent.adaptive_funding_equivalence import symbolic_identity
        if len(dest) == 2 and all(k in metrics for k in dest):
            for left, right in (tuple(dest), tuple(reversed(dest))):
                first, second = outputs.values()
                if (symbolic_identity({"ref": left}, first["expr"], metrics)
                        and symbolic_identity({"ref": right}, second["expr"], metrics)
                        and dest[left] != second["label"] and dest[right] != first["label"]):
                    return None  # Already separated; preserve the reviewed names and amounts.
        raise ProgramError("两类冻结的合计可能正确，但无法证明每笔只计入对应的原因。"
                           "请核对原文条件，提交公式中单一冻结金额，程序会按条件分别列示。",
                           owner="hold_policy", kind="coverage", rules=[proof["rule"]],
                           details={"failure_code": "withheld_destination_conflict",
                                    "combined_offset": proof["source"], "submitted": dest,
                                    "source_branches": list(proof["outputs"].values())})
    metrics.update(outputs)
    local_metrics.update(deepcopy(outputs))
    funding["destinations"] = deepcopy(proof["outputs"])
    return proof


def verify_withheld_branches(saved, metrics, bindings, rules, funding):
    generated = {k for k in metrics if k.startswith("source_withheld_branch:")}
    if "withheld_branch_projection" not in saved and not generated:
        return
    proof = saved.get("withheld_branch_projection")
    actual = _projection(metrics, bindings, rules, funding)
    if (not actual or actual[0] != proof or generated != set(actual[1])
            or funding["destinations"] != proof["outputs"]
            or any(metrics.get(k) != v for k, v in actual[1].items())):
        raise ProgramError("冻结原因与原文条件、金额公式或报表分类不再一致，请按本批原文重新核对两类冻结。",
                           owner="hold_policy", kind="coverage", details={"failure_code": "withheld_branch_projection"})
