"""Rehearse an answered lookup on real rows for the next reference draft.

This observation is not an approval. Only a fresh check in a complete
current binding can become executable after validation and review.
"""
from copy import deepcopy
from decimal import Decimal
import re

from bonus_agent.adaptive_sources import compile_inputs
from bonus_agent.commission_sources import ChainError
from bonus_agent.recovery import fingerprint
from bonus_agent.reference_comparison import (
    _alias_map, _compatible, _lookup, _physical_sheets, _required_attributes,
    nonzero_condition,
)
from bonus_agent.reference_conflicts import exclusion_evidence
from bonus_agent.reference_keys import reference_key_evidence
from bonus_agent.source_address_hints import addressed_rules
from bonus_core.engine.adaptive import CalculationProgram, ProgramError, validation_program_plan


def _attributes(checks, name, primary, detail, keys):
    # Only exact one-attribute comparisons on the same full key. A prior
    # predicate, stricter duplicate policy or other operation is not editable.
    pairs, by = {}, {}
    for check in checks:
        expr = check["expr"]
        a, b = [x["query"] for x in expr["args"]]
        left, right = a["value"]["field"], b["value"]["field"]
        match = {k: v["key"] for k, v in b["match"].items()}
        if (expr != {"op": "eq", "args": [_lookup("$project", {}, left),
                _lookup(name, {k: {"key": v} for k, v in match.items()}, right)]}
                or set(match.values()) != set(keys) or len(match) != len(keys)
                or by and match != by or left in pairs or right in pairs.values()
                or left in keys or right in match):
            return None
        _compatible(primary["fields"][left], detail["fields"][right])
        pairs[left] = right
        by = match
    for field, key in by.items():
        _compatible(primary["fields"][key], detail["fields"][field], key=True)
    return pairs, by


def _current_quote(catalog, rid, item):
    quote = item["quote"].strip()
    if not rid.startswith("Rans_"):
        return quote
    unit = rid.split(":", 1)[0]
    block = catalog.blocks[unit]
    text = block["text"]
    if (item.get("unit") != unit or block["authority"]["kind"] != "question_answer"
            or block["authority"]["value"] != text or block.get("superseded_entirely")
            or block.get("active_text", text) != text or text.count(quote) != 1):
        raise ValueError("no longer an active answer")
    return quote


def _aliases(catalog, detail, pairs, rules):
    # A single explicit equivalence must already be linked on this very
    # field, never inferred by comparing values or trying different mappings.
    aliases = []
    for field in pairs.values():
        spec = detail["fields"][field]
        if spec["kind"] != "text":
            continue
        for rid in spec.get("rules", []):
            item = rules[rid]
            match = re.fullmatch(r"([\w.-]+)即([\w.-]+)。?", _current_quote(catalog, rid, item))
            if match and item.get("phase") == "reference_mapping":
                if rid.startswith("Rans_"):
                    text = catalog.blocks[item["unit"]]["text"]
                    # Do not extract a literal equivalence from a negated
                    # statement, an option or a conditional example.
                    sentence, = [s for s in re.split(r"[。；!?！？]", text) if match[0].rstrip("。") in s]
                    if (re.search(r"若|如果|假设|仅当|例外|不认|不按|不采|不是|不等|不适用|未确认|作废", sentence)
                            or not re.search(r"(?:^|[，,])\s*" + re.escape(match[0].rstrip("。")) + r"\s*$", sentence)):
                        raise ValueError("ambiguous alias")
                aliases.append({"field": field, "from": match[1], "to": match[2], "rule": rid})
    return aliases, _alias_map({"aliases": aliases, "pairs": pairs}, [x["rule"] for x in aliases], rules, detail)


def _program(catalog, scope, name, ds, checks, period):
    population = scope["population"]
    primary = population["dataset"]
    if primary == name or name.startswith("$"):
        raise ValueError("not an independent detail")
    data = {primary: scope["datasets"][primary], name: ds}
    inputs = compile_inputs(catalog, data, {}, {}, period=period, owner="reference_mapping")
    return data, CalculationProgram(inputs, validation_program_plan(population, checks=checks), period)


def _trial(catalog, scope, rules, period, record):
    block_id = "Rans_" + record["answer_id"]
    block = catalog.blocks[block_id]
    answer = block["text"]
    if (block["authority"]["kind"] != "question_answer" or block["authority"]["value"] != answer
            or block.get("superseded_entirely") or block.get("active_text", answer) != answer
            or re.search(r"不采|不按|不要|不用|不使用|不选|不应|未确认|暂|疑问|例外|作废|如果|假设|仅当|[?？]", answer)):
        return None
    sid, mentioned = addressed_rules({block_id: {"quote": answer}})[block_id]
    base = record["candidate"]
    if record["digest"] != fingerprint(base):
        return None
    name = record["dataset"]
    ds = deepcopy(base["datasets"][name])
    source, = ds["sources"]
    if source["sheet"] != sid or ds["grain"]["kind"] != "detail" or source.get("unpivot"):
        return None
    anchor, = [c for c in base["checks"] if c["id"] == record["check_id"]]
    rule, = anchor["rules"]
    checks = deepcopy([c for c in base["checks"] if rule in c["rules"]])
    if not checks or any(c["rules"] != [rule] or c.get("owner") != "reference_mapping" for c in checks):
        return None
    population = scope["population"]
    main = scope["datasets"][population["dataset"]]
    pairs, by = _attributes(checks, name, main, ds, population["keys"])
    _current_quote(catalog, rule, rules[rule])
    subject = _required_attributes(catalog, main, ds, pairs, [rules[rule]])
    if _physical_sheets(catalog, main, [*by.values(), *pairs]) & _physical_sheets(catalog, ds, [*by, *pairs.values()]):
        return None

    # Reproduce the actual failing group on current inputs. Never trust
    # examples or row counts copied from the interrupted model turn.
    data, original = _program(catalog, scope, name, ds, checks, period)
    try:
        original.basis()
    except ProgramError as error:
        if error.metric != record["check_id"] or error.dataset != name:
            return None
        evidence = exclusion_evidence(catalog, data, rules, error)
        if not evidence:
            return None
        choice, = evidence["possible_scope_rules"]
        observations = reference_key_evidence(catalog, data, original, error)
    else:
        return None
    column = choice["column"]
    cols = source["columns"]
    if column not in mentioned or column in cols.values():
        return None
    field = "nonzero_" + column
    if field in ds["fields"]:
        return None
    ds["fields"][field] = {"kind": "number", "nullable": False}
    cols[field] = column
    # A trial may precede clause numbering. Require an explicit sentence
    # on this sheet and these attributes, never invent a new rule ID.
    conditions = []
    for sentence in answer.split("。"):
        if not sentence.strip():
            continue
        try:
            where = nonzero_condition(catalog, ds, field, sentence.strip(), pairs.values(), subject)
        except ProgramError:
            continue
        conditions.append((where, sentence.strip()))
    (where, quote), = conditions
    changes = {}
    for observation in observations:
        selected = observation["selected"]
        alternatives = set(observation["columns"]) & set(mentioned)
        if len(alternatives) != 1:
            return None
        target, = alternatives
        if selected != target:
            key = observation["field"]
            changes[key] = {"from": selected, "to": target}
            cols[key] = target
    _physical_sheets(catalog, ds, [*by, *pairs.values(), field])
    aliases, mapping = _aliases(catalog, ds, pairs, rules)
    for check in checks:
        args = check["expr"]["args"]
        old = args[1]["query"]
        attr = old["value"]["field"]
        args[1] = _lookup(name, old["match"], attr, where=where, alias=mapping.get(attr))

    # An incomplete or conflicting result never becomes a positive hint.
    data, trial = _program(catalog, scope, name, ds, checks, period)
    count = len(trial.basis()["projects"])
    if not count:
        return None
    proofs = reference_key_evidence(catalog, data, trial)
    zero_cells = [cell["cell"] for cell in choice["observations"] if Decimal(cell["value"]) == 0]
    return {"observations_only": True, "current_answer_id": record["answer_id"], "sheet": sid,
            "subject": subject, "zero_examples": zero_cells,
            "objects": count, "checks": [c["id"] for c in checks], "prior_check_rule": rule,
            "column_changes": changes, "columns": {k: cols[k] for k in [*by, *pairs.values(), field]},
            "by": by, "pairs": pairs, "nonzero_column": column, "nonzero_statement": quote,
            "aliases": aliases, **({"observed": proofs[0]} if len(proofs) == 1 else {}),
            "instruction": "仅这组核对已按本批答复在原件上试算。核实同名列、完整键、零值条件和别名适用范围，"
                           "按当前实际条款重新绑定。仍须提交全部必要参考来源和检查，不得覆盖其他取数、引用旧审批或将试算当作业务授权。"}


def lookup_trial(catalog, scope, rules, period, record):
    """Optional observations never replace the normal author or independent gate."""
    try:
        return _trial(catalog, scope, rules, period, record)
    except (ProgramError, ChainError, ValueError, TypeError, LookupError, ArithmeticError, AttributeError):
        return None


def answered_trial(stored, state, catalog, reviewer, period):
    """Use only today's scope and rule index. No cached amounts, verdict or draft."""
    from bonus_agent.reference_resume import answered_lookup

    record = answered_lookup(stored, state, catalog, reviewer)
    if not record:
        return None
    trial = lookup_trial(catalog, state.get("specs", {}).get("scope_mapping"),
                         state.get("adaptive_rule_obligation_index", {}), period, record)
    if trial:
        from bonus_agent.reference_continuity import reference_continuity

        sources = reference_continuity(stored, state, catalog, record)
        if sources:
            trial["sources_to_recheck"] = sources
            trial["instruction"] += (
                "另逐项核对 sources_to_recheck 中本轮草稿未覆盖的来源。"
                "这些线索来自同案旧取数、同表规则或下游引用，只按当前条款和原件决定是否仍需使用。"
                "不得直接照搬旧列、旧关系或重复添加已由其他来源满足的条款。"
            )
        return {**trial, "prior_round": record["round"], "prior_candidate_digest": record["digest"]}
    return None
