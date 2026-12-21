"""Small, read-only continuity hints for an already verified answered lookup."""
from __future__ import annotations

from itertools import chain
import re

from openpyxl.utils import column_index_from_string, coordinate_to_tuple

from bonus_agent.adaptive_audit import deep_receipt
from bonus_agent.adaptive_rules import PHASES, normalized
from bonus_agent.adaptive_sources import _field_spec, _unpivot_view, validate_dataset_container_shapes
from bonus_agent.recovery import fingerprint


_TASK = "reference_mapping"
_INVALID = (ValueError, TypeError, LookupError, AttributeError, ArithmeticError)


def _prior(stored, state, record):
    from bonus_agent.commission_chain import physical_binding_epoch, source_binding_epoch

    if (physical_binding_epoch(stored) != physical_binding_epoch(state)
            or any(stored.get(k) != state.get(k) for k in (
                "mode", "scheme", "award_target", "partition_parent_period", "model_route_fingerprint"))
            or fingerprint(record["candidate"]) != record["digest"]
            or stored["adaptive_rejected_candidates"][_TASK]["digest"] != record["digest"]):
        return None
    spec = stored["specs"][_TASK]
    # A node receipt may have been cleared after a later failure. Match
    # actual prior bytes and authority, without restoring any approval.
    history = chain(reversed(stored["events"]), reversed(stored.get("candidate_archive", [])))
    event = next((e for e in history if e.get("node") == _TASK and e.get("status") == "PASS"
                  and isinstance(e.get("result"), dict) and e["result"].get("receipt")), None)
    if not event or event["round"] > record["round"] or event.get("source_binding_epoch") != source_binding_epoch(stored):
        return None
    receipt = event["result"]["receipt"]
    if (deep_receipt(receipt) and not receipt["semantic_review"].get("simulated")
            and receipt["reviewer"] == stored["events"][-1]["model"]
            and receipt["inputs"] == event["task_input_fingerprint"] and receipt["output"] == fingerprint(spec)):
        return spec["datasets"], event["round"]


def _columns(ds, source, sheet, period):
    fields = ds["fields"]
    for name, field in fields.items():
        _field_spec(field, name, _TASK)
    if not set(ds["grain"]["keys"]) <= fields.keys() or source.keys() - {
            "sheet", "header_row", "header_rows", "start_row", "end_row", "columns", "unpivot"}:
        return []
    start, end = source.get("start_row", source["header_row"] + 1), source.get("end_row", len(sheet.rows))
    if not source["header_row"] < start <= end <= len(sheet.rows):
        return []
    pivot, wide = _unpivot_view(sheet, source, fields, period, _TASK)
    expected = set(fields) - ({pivot["label"], pivot["value"]} if pivot else set())
    if source["columns"].keys() != expected:
        return []
    columns = list(source["columns"].values()) + [v["column"] for v in wide]
    if not columns or len(columns) != len(set(columns)):
        return []
    headers = [normalized(str(x)) if x is not None else "" for x in sheet.header_values(source)]
    for col in columns:
        index = column_index_from_string(col)
        raw = sheet.header_label(source, index, verify=True)
        if raw is None or not (label := normalized(str(raw))) or headers[index-1] != label or headers.count(label) != 1:
            return []
    return sorted(columns, key=column_index_from_string)


def _downstream(stored, state, turn):
    """Only a real program-generated, direct keyed lookup from that same round."""
    links = {}
    keys = state["specs"]["scope_mapping"]["population"]["keys"]
    for event in chain(stored["events"], stored.get("candidate_archive", [])):
        if event.get("round") != turn or event.get("status") != "PASS":
            continue
        task = event["node"]
        receipt = stored["receipts"].get(task)
        if not receipt or receipt.get("reviewer") != "程序" or receipt.get("status") != "PASS":
            continue
        data = event.get("result")
        if (not isinstance(data, dict) or data.get("receipt") != receipt or "proof" not in data
                or receipt["output"] != fingerprint(data["proof"]) or data["proof"] != stored["specs"].get(task)
                or state["specs"].get(task, data["proof"]) != data["proof"]):
            continue
        for metric in data["proof"].get("metrics", {}).values():
            expr = metric.get("expr")
            if not isinstance(expr, dict) or set(expr) != {"query"}:
                continue
            q = expr["query"]
            if not isinstance(q, dict) or not isinstance(q.get("value"), dict) or set(q["value"]) != {"field"}:
                continue
            if q["match"] != {key: {"key": key} for key in keys}:
                continue
            ds = stored["specs"][_TASK]["datasets"].get(q["dataset"], {})
            if (ds and set(keys) == set(ds["grain"]["keys"]) and q["value"]["field"] in ds["fields"]
                    and metric.get("rules") and metric.get("owner") == stored["task_owners"].get(task)
                    and all(state["adaptive_rule_obligation_index"].get(rid, {}).get("phase") == metric["owner"]
                            for rid in metric["rules"])):
                links.setdefault(q["dataset"], set()).update(metric["rules"])
    return links


def _evidence(stored, state, catalog, sheet, rules):
    # A rule in a mixed sheet is a reason to recheck the sheet, not a
    # statement that every column in its historical view is still required.
    same_sheet = not rules
    current = state["adaptive_rule_obligation_index"]
    if same_sheet:
        inventory = state["specs"]["adaptive/source_inventory"]["sheets"][sheet.id]
        if inventory["kind"] != "mixed":
            return []
        locations = {sheet.name + "!" + c for c in inventory["rule_cells"]}
        rules = {rid for rid, item in current.items() if item["source"]["file"] == sheet.file
                 and item["source"]["where"] in locations}
    for rid in rules:
        if not re.fullmatch(r"[A-Za-z][a-zA-Z0-9_-]{0,63}:[0-9]+", rid):
            return []
        item = current[rid]
        uid = item["unit"]
        raw = state["adaptive_rule_sources"][uid]
        if (item != stored["adaptive_rule_obligation_index"].get(rid) or item["phase"] not in PHASES[1:5]
                or uid.startswith("Rans_") or not rid.startswith(uid + ":")
                or raw != stored["adaptive_rule_sources"].get(uid) or raw["file"] not in state["files"]
                or state["adaptive_rule_decisions"][uid]["disposition"] != "operative"
                or item["source"] != {"file": raw["file"], "where": raw["where"]}
                or not item["quote"] or item["quote"] not in raw["text"]):
            return []
        if same_sheet:
            row, col = coordinate_to_tuple(raw["where"].rsplit("!", 1)[1])
            if str(sheet.literal(row, col, display=True)).strip() != raw["text"]:
                return []
        else:
            block = catalog.blocks[uid]
            if (block.get("superseded_entirely") or block.get("active_text", block["text"]) != raw["text"]
                    or any(block.get(k) != v for k, v in raw.items())):
                return []
    return sorted(rules)


def reference_continuity(stored, state, catalog, record) -> list[dict]:
    """After answered_lookup: names and column letters only. Never merge bindings."""
    try:
        if not (prior := _prior(stored, state, record)):
            return []
        history, turn = prior
        scope = state["specs"]["scope_mapping"]["datasets"]
        current = record["candidate"]["datasets"]
        used = {s["sheet"] for group in (scope, current) for ds in group.values() for s in ds["sources"]}
        links = _downstream(stored, state, turn)
    except _INVALID:
        return []
    result = []
    for name, ds in history.items():
        try:
            if name in scope or name in current or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,63}", name):
                continue
            validate_dataset_container_shapes({name: ds}, owner=_TASK)
            (source,) = ds["sources"]
            sid = source["sheet"]
            if sid in used or ds.get("relationships"):
                continue
            sheet = catalog.sheet(source)
            location = {"file": sheet.file, "coordinate": sheet.name, "kind": "sheet"}
            if (sheet.id != sid or sheet.file not in state["files"] or not re.fullmatch(r"S[1-9][0-9]*", sid)
                    or any(s["source_manifest"][sid] != location for s in (stored, state))
                    or state["specs"]["adaptive/source_inventory"]["sheets"][sid]["kind"] not in ("data", "mixed")):
                continue
            columns = _columns(ds, source, sheet, state["period"])
            refs = {rid for part in [ds, ds["grain"], *ds["fields"].values(), source.get("unpivot", {})]
                    for rid in part.get("rules", [])}
            basis = "prior_binding" if refs else "downstream_query" if name in links else "sheet_rule"
            rules = _evidence(stored, state, catalog, sheet, refs or links.get(name))
            if columns and rules:
                result.append(dict(sheet=sid, prior_dataset=name, rules=rules, columns=columns, basis=basis))
        except _INVALID:
            continue
    return result
