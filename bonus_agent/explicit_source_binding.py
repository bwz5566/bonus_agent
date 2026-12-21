"""Attach strictly evidenced answer citations to a primary source draft.

No new columns, data, filters or check receipts. Ambiguous mentions are left
untouched for the normal author, coverage validator and independent reviewer.
"""
from __future__ import annotations

import re
from pathlib import Path

from openpyxl.utils.cell import get_column_letter


def _active(catalog, rid, rule):
    """Demand the current answer itself and a complete, operative sentence."""
    if not isinstance(rule, dict) or not isinstance(rid, str):
        return False
    if (rule.get("id") != rid or rule.get("phase") != "reference_mapping"
            or rule.get("level") != "source" or rule.get("operation") != "binding"
            or rule.get("kind") not in ("policy", "table")
            or any(rule.get(k) for k in ("formula", "parameter_provenance", "actual_answer_consumer", "source_effect"))):
        return False
    unit, _, index = rid.rpartition(":")
    if not unit.startswith("Rans_") or unit != rule.get("unit") or not re.fullmatch("[1-9][0-9]*", index):
        return False
    block = getattr(catalog, "blocks", {}).get(unit, {})
    auth = block.get("authority") or {}
    qid = unit[len("Rans_"):]
    scope = getattr(catalog, "quality_scope", None)
    if (not scope or auth.get("scope") != scope or auth.get("kind") != "question_answer"
            or not auth.get("decision_key") or auth.get("id") != qid or block.get("where") != qid
            or rule.get("source") != {"file": block.get("file"), "where": qid}):
        return False
    questions = [q for q in getattr(catalog, "quality_questions", []) if q.get("id") == qid]
    if len(questions) != 1:
        return False
    q = questions[0]
    text, quote = block.get("text"), rule.get("quote")
    if (block.get("superseded_entirely") or block.get("active_text", text) != text
            or q.get("withdrawn") or q.get("scope_fingerprint") != scope or q.get("decision_type") != "binding"
            or not isinstance(q.get("evidence"), list)
            or not any(isinstance(e, dict) and e.get("ok") for e in q["evidence"])
            or q.get("decision_key") != auth["decision_key"] or not isinstance(text, str)
            or text != auth.get("value") or str(q.get("answer")).strip() != text or not isinstance(quote, str)):
        return False
    # Do not accept a model selecting just the affirmative fragment of a
    # conditional, negative or cross-sheet comparison.
    if re.search(r"举例|示例|例如|仅供|作废|撤回|失效|待确认|暂定|草案|不要采用|不适用|并非|反例|切勿|否决|取消|[?？]", text):
        return False
    return sum(s.strip() == quote.strip().removesuffix("。") for s in text.split("。")) == 1


def _instruction(quote):
    text = quote.strip().removesuffix("。").translate(str.maketrans("（），：", "(),:"))
    m = re.fullmatch(r"(取|读取|按)《([^《》]+)》([^()《》]+)\((S[1-9][0-9]*)\)(.+)", text)
    if not m:
        return None
    verb, book, tab, sid, fields = m.groups()
    subject = None
    if verb == "按":
        read = re.fullmatch(r"(.+?)逐([\u4e00-\u9fff]{1,12})读取(?:,([A-Z]{1,3}列为.+))?", fields)
        if not read:
            return None
        fields, subject, tail = read.groups()
        if tail:
            fields += "、" + tail
    if re.search(r"例如|示例|若|如果|除非|否则|筛选|排除|不取|核对|核查|匹配|关联|验证|校验|或者|仅取", fields):
        return None
    claims = {}
    for token in re.split(r"[、,和及](?=[A-Z]{1,3}列)", fields):
        item = re.fullmatch(r'([A-Z]{1,3})列(?:为)?(?:“([^”]+)”|「([^」]+)」|([\w:()]+))', token)
        if not item or item[1] in claims:
            return None
        claims[item[1]] = item[2] or item[3] or item[4]
    return book, tab, sid, subject, claims


def _one_sheet(catalog, sheet, book, tab):
    # A download counter alone is never identity. Require a unique physical
    # workbook first, then a single matching tab and the named sheet ID.
    files = set()
    for s in catalog.sheets.values():
        stem = Path(s.file).stem
        if book in (s.file, stem, re.sub(r" \([0-9]+\)$", "", stem)):
            files.add(s.file)
    if files != {sheet.file}:
        return False
    tabs = [s for s in catalog.sheets.values() if s.file == sheet.file and tab in (s.name, s.name + "表")]
    return len(tabs) == 1 and tabs[0] is sheet


def _individual(subject, ds, pop, rules):
    if not subject:
        return True
    grain = ds.get("grain", {})
    if (not isinstance(grain, dict) or not isinstance(grain.get("rules"), list)
            or not isinstance(pop.get("keys"), list) or not pop["keys"] or grain.get("keys") != pop["keys"]
            or not isinstance(pop.get("rules"), list) or any(not isinstance(k, str) or k not in ds["fields"] for k in pop["keys"])):
        return False
    # "Per object" cannot be inferred from a coincidentally unique column.
    for rid in grain.get("rules", []):
        r = rules.get(rid, {}) if isinstance(rid, str) else {}
        if (rid in pop["rules"] and r.get("phase") == "scope_mapping"
                and isinstance(r.get("quote"), str)
                and not re.search(r"不|若|如果|例如|示例|除非|切勿|不可|禁止|否|作废|待确认|例外|[?？]", r["quote"])
                and re.search(r"相同[,，]?(?:归为|合并为|归并为|归集为)(?:一个|同一)" + subject + r"。?$", r.get("quote", ""))):
            return True
    return False


def _physical(catalog, datasets, ds):
    sources = ds.get("sources")
    if not isinstance(sources, list) or len(sources) != 1 or not isinstance(sources[0], dict):
        return None
    src = sources[0]
    if not isinstance(src.get("sheet"), str) or set(src) - {"sheet", "header_row", "columns", "start_row", "end_row"}:
        return None
    sheet = catalog.sheets.get(src.get("sheet"))
    h, columns = src.get("header_row"), src.get("columns")
    if (sheet is None or type(h) is not int or not 1 <= h < len(sheet.rows)
            or src.get("start_row", h + 1) != h + 1 or src.get("end_row", len(sheet.rows)) != len(sheet.rows)
            or any(first <= h <= last for _, first, _, last in sheet.merges)
            or not isinstance(columns, dict) or not isinstance(ds.get("fields"), dict)
            or set(columns) != set(ds["fields"]) or any(not isinstance(c, str) for c in columns.values())
            or len(set(columns.values())) != len(columns)):
        return None
    if any(not isinstance(other, dict) or not isinstance(other.get("sources"), list)
           or any(not isinstance(s, dict) for s in other["sources"]) for other in datasets.values()):
        return None
    if sum(s.get("sheet") == sheet.id for other in datasets.values() for s in other["sources"]) != 1:
        return None
    headers = {get_column_letter(i): v.strip().translate(str.maketrans("（）：", "():"))
               for i, v in enumerate(sheet.rows[h-1], 1) if isinstance(v, str) and v.strip() and not v.startswith("=")}
    return sheet, h, headers, {c: f for f, c in columns.items()}


def _qualified(header):
    # Only an explicit spreadsheet sum caption has this lossless reading.
    # No synonym matching, free token rearrangement or unit conversions.
    m = re.fullmatch(r"求和项:(\w+)\((\w+)\)", header)
    return m[2] + m[1] if m else None


def attach_explicit_bindings(catalog, scope, rules) -> list[dict]:
    """Cite current, verified physical instructions on a draft, atomically per rule."""
    if not isinstance(scope, dict) or set(scope) != {"datasets", "population"}:
        return []
    datasets, pop = scope["datasets"], scope["population"]
    if not isinstance(pop, dict) or not isinstance(datasets, dict) or not isinstance(rules, dict):
        return []
    name = pop.get("dataset")
    ds = datasets.get(name) if isinstance(name, str) else None
    if not isinstance(ds, dict) or ds.get("purpose") == "lookup":
        return []
    active = {rid: r for rid, r in rules.items() if _active(catalog, rid, r)}
    if not active:
        return []
    physical = _physical(catalog, datasets, ds)
    if not physical:
        return []
    sheet, h, headers, by_column = physical
    direct, pending = {}, {}
    for rid, rule in active.items():
        if not (instruction := _instruction(rule["quote"])):
            continue
        book, tab, sid, subject, claims = instruction
        if sid != sheet.id or not _one_sheet(catalog, sheet, book, tab) or not _individual(subject, ds, pop, rules):
            continue
        needs_witness = []
        for column, label in claims.items():
            field = ds["fields"].get(by_column.get(column))
            heading = headers.get(column)
            if (not heading or not isinstance(field, dict) or not isinstance(field.get("rules", []), list)
                    or list(headers.values()).count(heading) != 1):
                break
            if label != heading:
                if (not subject or field.get("kind") not in ("number", "money")
                        or [c for c, v in headers.items() if label in (v, _qualified(v))] != [column]):
                    break
                needs_witness.append(column)
        else:
            if not needs_witness:
                for column in claims:
                    direct.setdefault(column, []).append(rid)
            pending[rid] = claims, needs_witness

    changes = []
    fields = dict(ds["fields"])
    for rid, (claims, needs_witness) in pending.items():
        witnesses = {c: next((x for x in direct.get(c, []) if active[x]["unit"] != active[rid]["unit"]), None)
                     for c in needs_witness}
        if not all(witnesses.values()):
            continue
        evidence = {}
        for col, label in claims.items():
            key = by_column[col]
            field = fields[key]
            if rid in field.get("rules", []):
                continue
            evidence[key] = {"cell": f"{col}{h}", "heading": headers[col], "label": label,
                             "previous_rules": list(field["rules"]) if "rules" in field else None,
                             **({"direct_witness": witnesses[col]} if col in needs_witness else {})}
            fields[key] = {**field, "rules": [*field.get("rules", []), rid]}
        if evidence:
            changes.append({"kind": "explicit_physical_binding", "rule": rid, "dataset": name,
                            "sheet": sheet.id, "file": sheet.file, "tab": sheet.name, "fields": evidence})
    if changes:
        scope["datasets"] = {**datasets, name: {**ds, "fields": fields}}
    return changes


def physical_answer_evidence(catalog, scope, rules):
    """Reconstruct claimed primary field links from current answer and cells.

    Remove candidate citations on a private copy so rechecking cannot pass
    solely because the submitted field already cites that answer.
    """
    from copy import deepcopy

    candidates = {rid for rid, rule in rules.items() if _active(catalog, rid, rule)}
    if not candidates:
        return {}
    check = deepcopy(scope)
    fields = check["datasets"][check["population"]["dataset"]]["fields"]
    previous = {name: field.get("rules", []) for name, field in fields.items()}
    for field in fields.values():
        if "rules" in field:
            field["rules"] = [rid for rid in field["rules"] if rid not in candidates]
    result = {}
    for item in attach_explicit_bindings(catalog, check, rules):
        rid = item["rule"]
        if all(rid in previous[name] for name in item["fields"]):
            for proof in item["fields"].values():
                proof.pop("previous_rules", None)
            result[rid] = item
    return result


def verify_physical_answer_evidence(catalog, scope, rules, saved):
    from bonus_core.engine.adaptive import ProgramError

    if "physical_answer_evidence" not in saved:
        return  # Legacy versions were issued without this evidence.
    actual = physical_answer_evidence(catalog, scope, rules)
    if not actual or actual != saved["physical_answer_evidence"]:
        raise ProgramError("已确认的取数位置与本批答复、原件表头或实际列引用不一致，请重新核对主表。",
                           owner="scope_mapping", kind="coverage")
