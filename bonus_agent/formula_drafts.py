"""Exact-scope, advisory drafts for formula authoring only.

A change of data can require different calculations. Always use the current
source compiler, fresh independent review, and the new batch's approval.
Never cache a source binding, a person, an output value or a decision.
"""
from __future__ import annotations

from copy import deepcopy
import re

from bonus_agent.recovery import fingerprint

_TASK = re.compile(r"adaptive/(?:project|coefficient|hold)_policy/group/[A-Za-z][A-Za-z0-9_]*")
_VERSION = "physical_formula_drafts_v1"


def _unqualified(state):
    return any(state.get(k) for k in (
        "questions", "initial_instruction", "active_rules", "recipient_overrides",
        "partition_parent_period", "prior_accepted_specs",
    ))


def draft_key(state, catalog, scenario, payload, *, simulated=False):
    """Match complete task semantics, policy origins and current physical schema.

    The normal receipt identity still includes *all* data file hashes. This
    separate key is only for an unapproved starting draft for a new review.
    """
    name = payload["node"]
    if (not _TASK.fullmatch(name) or _unqualified(state) or state.get("prior_approved_basis") or payload.get("answers")
            or payload.get("data", {}).get("financial_revision")):
        return None
    try:
        clauses = state["adaptive_rule_obligation_index"]
        proofs = state["adaptive_rule_unit_proofs"]
        files = state["files"]
        if not clauses or not proofs or set(files) != set(state["source_order"]):
            return None
        policy = {}
        for rule in clauses.values():
            source = rule["source"]["file"]
            # Sheet-backed policy parameters use source IDs issued by the
            # physical reader. Require the original policy file, not only
            # a table with the same shape and a valid number in the old cell.
            address = re.fullmatch(r"(S[1-9][0-9]*)R[1-9][0-9]*", rule["unit"])
            if address and catalog.sheets[address[1]].file != source:
                return None
            if rule["unit"] not in proofs or source not in files:
                return None
            policy[source] = files[source]
        units = {uid: (proof["digest"], fingerprint(proof["proposal"])) for uid, proof in proofs.items()}
        schema = {}
        for phase in ("scope_mapping", "reference_mapping"):
            binding = state["specs"][phase]
            if state["receipts"][phase]["output"] != fingerprint(binding):
                return None
            headers = []
            for dataset in binding["datasets"].values():
                for src in dataset["sources"]:
                    sheet = catalog.sheets[src["sheet"]]
                    headers.append((sheet.file, sheet.name, sheet.header_values(src)))
            schema[phase] = (binding, headers)
        # The program profile protects operator semantics. The prompt,
        # available symbols and review modes also have to match exactly.
        return fingerprint({
            "version": _VERSION, "simulated": simulated, "scenario": scenario, "mode": state["mode"],
            "profile": state["profile"], "route": state["model_route_fingerprint"],
            "period": state["period"], "files": state["source_order"],
            "sheets": [(s.id, s.file, s.name) for s in catalog.sheets.values()],
            "policy": policy, "clauses": clauses, "units": units, "schema": schema,
            "task": {k: v for k, v in payload.items() if k != "identity"},
        })
    except (TypeError, KeyError, AttributeError, IndexError, ValueError):
        return None


def _expression(expr):
    """Only symbolic arithmetic and column queries, without data literals."""
    if not isinstance(expr, dict):
        return False
    if len(expr) == 1 and set(expr) <= {"field", "key", "param", "ref"}:
        return isinstance(next(iter(expr.values())), str)
    if set(expr) == {"op", "args"} and isinstance(expr["args"], list):
        op, args = expr["op"], expr["args"]
        if op == "round":
            return len(args) == 2 and type(args[1]) is int and 0 <= args[1] <= 8 and _expression(args[0])
        return op in ("add", "sub", "mul", "div", "min", "max", "abs") and all(map(_expression, args))
    if set(expr) == {"query"} and isinstance(expr["query"], dict):
        q = expr["query"]
        return (not set(q) - {"dataset", "aggregate", "match", "empty", "nulls", "value", "duplicates"}
                and q.get("empty") == "error" and q.get("nulls") == "error"
                and _expression(q.get("value")) and isinstance(q.get("match"), dict)
                and all(map(_expression, q["match"].values())))
    return False


def _restricted(value, clauses):
    """The optional library accepts no free labels, narrative or literal payouts."""
    if not isinstance(value, dict) or set(value) != {
        "metrics", "parameters", "schedules", "checks", "formula_bindings"
    } or value["checks"] != [] or value["schedules"] != {} or not value["metrics"]:
        return False
    for name, metric in value["metrics"].items():
        if (set(metric) != {"expr", "owner", "type", "rules"} or metric["type"] != "number"
                or not _expression(metric["expr"])):
            return False
    for param in value["parameters"].values():
        if (set(param) != {"kind", "unit", "source", "rules"}
                or set(param["source"]) != {"sheet", "row", "column"}
                or not re.fullmatch(r"S[1-9]\d*", param["source"]["sheet"])
                or not re.fullmatch("[A-Z]{1,3}", param["source"]["column"])
                or type(param["source"]["row"]) is not int or param["source"]["row"] <= 0):
            return False
        address = param["source"]
        unit = f'{address["sheet"]}R{address["row"]}'
        if not any(clauses[rid]["unit"] == unit for rid in param["rules"]):
            return False
    for rid, binding in value["formula_bindings"].items():
        if set(binding) != {"target", "symbols"}:
            return False
        for symbol, ref in binding["symbols"].items():
            if not symbol or symbol not in clauses[rid]["quote"] or not _expression(ref):
                return False
    def symbolic(item):
        if type(item) is int:
            return True
        if isinstance(item, list):
            return all(symbolic(x) for x in item)
        if isinstance(item, dict):
            return all(symbolic(k) and symbolic(v) for k,v in item.items())
        return isinstance(item, str) and (item in clauses or bool(re.fullmatch(r"\$?[A-Za-z_][A-Za-z_0-9]{0,79}", item)))
    return (symbolic(value["metrics"]) and symbolic(value["parameters"])
            and all(symbolic(v["target"]) and symbolic(list(v["symbols"].values()))
                    for v in value["formula_bindings"].values()))


def accepted_drafts(state, sources):
    """Called only inside the accepted-case merge with the write lock held."""
    from bonus_agent.adaptive_audit import deep_receipt

    if (state.get("status") != "OK" or _unqualified(state)
            or not isinstance(state.get("adaptive_formula_inputs"), dict) or not sources
            or len(sources) != len(state.get("adaptive_rule_unit_proofs", {}))
            or any(not deep_receipt(state["receipts"].get(t)) for t in ("basis_review", "settlement_review"))):
        return {}
    result = {}
    for task, stamp in state["adaptive_formula_inputs"].items():
        try:
            receipt = state["receipts"][task]
            proposal = state["specs"][task]
            if (not _TASK.fullmatch(task) or not deep_receipt(receipt)
                    or bool(receipt["semantic_review"].get("simulated")) != stamp["simulated"]
                    or not receipt.get("reviewer") or receipt["reviewer"] == "程序"
                    or receipt["inputs"] != stamp["inputs"] or receipt["output"] != fingerprint(proposal)
                    or state["task_inputs"][task] != stamp["inputs"]):
                continue
            draft = deepcopy(proposal)
            # Reconstruct exact titles from current rule text where possible.
            # Free-form model labels and old row values never leave this case.
            titles = {}
            for mid, metric in draft["metrics"].items():
                label = metric.pop("label")
                for rid in metric["rules"]:
                    quote = state["adaptive_rule_obligation_index"][rid]["quote"]
                    pos = quote.find(label)
                    if pos >= 0 and label:
                        titles[mid] = [rid, pos, len(label)]
                        break
            if not _restricted(draft, state["adaptive_rule_obligation_index"]):
                continue
            record = {"draft": draft, "titles": titles, "review": fingerprint(receipt), "key": stamp["key"],
                      "sources": {k: s["proposal_digest"] for k, s in sources.items()}}
            result[stamp["key"]] = {**record, "digest": fingerprint(record)}
        except (KeyError, AttributeError, ValueError, TypeError, IndexError, RecursionError):
            continue
    return result


def current_candidate(memory, key, state, group):
    """Read only live, digest-checked advice. Never hydrate a saved review."""
    from bonus_agent.adaptive_memory import memory_record_problem
    if (_unqualified(state) or not isinstance(memory.data.get("formula_drafts"), dict)
            or key not in memory.data["formula_drafts"]):
        return None
    data = memory._load()
    try:
        record = data["formula_drafts"][key]
        if (record["key"] != key or not record["review"] or not record["sources"]
                or len(record["sources"]) != len(state["adaptive_rule_unit_proofs"])
                or record["digest"] != fingerprint({k: v for k,v in record.items() if k != "digest"})):
            return None
        expected_mode = next((v.get("simulated") for v in state.get("adaptive_formula_inputs", {}).values()
                              if v.get("key") == key), None)
        if type(expected_mode) is not bool:
            return None
        for source, digest in record["sources"].items():
            origin = data["sources"][source]
            if (source in data["withdrawals"]["sources"] or memory_record_problem("sources", origin)
                    or origin.get("simulated") != expected_mode or origin["proposal_digest"] != digest):
                return None
        draft = deepcopy(record["draft"])
        if not _restricted(draft, state["adaptive_rule_obligation_index"]):
            return None
        labels = group["metrics"]
        if not isinstance(labels, dict) or draft["metrics"].keys() != labels.keys():
            return None
        for mid, metric in draft["metrics"].items():
            if not isinstance(labels[mid], str) or not labels[mid]:
                return None
            metric["label"] = labels[mid]
            if mid in record["titles"]:
                rid, start, size = record["titles"][mid]
                quote = state["adaptive_rule_obligation_index"][rid]["quote"]
                if rid not in metric["rules"] or start < 0 or size < 1 or start + size > len(quote):
                    return None
                metric["label"] = quote[start:start+size]
        return draft, {"scope_digest": key, "prior_review_digest": record["review"],
                       "source_units": len(record["sources"]), "kind": _VERSION}
    except (KeyError, AttributeError, ValueError, TypeError, IndexError, RecursionError):
        return None
