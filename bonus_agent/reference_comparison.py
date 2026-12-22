"""Compile one explicitly requested cross-sheet comparison into existing engine checks.

Only the proposed reference contract accepts this shorthand. The reviewed,
stored, executed and replayed representation remains ordinary engine JSON.
"""
from __future__ import annotations

from copy import deepcopy
import re

from openpyxl.utils import column_index_from_string

from bonus_core.engine.adaptive import ProgramError


HELP = (
    "原文明确“某表（表号）逐列列出核对字段，按同一对象核对”或“各对象的属性列表与某表核对”时，可在一条 checks 的 expr 使用简式，其他情况用完整查询。"
    '{"compare_by_key":{"dataset":"已绑定明细ID","by":{"明细键":"主键"},'
    '"pairs":{"主表属性":"明细属性"}}}。by 必须覆盖全部主键，pairs 必须包含该条款的全部核对项。'
    '程序按对象严格查齐、核对唯一值。仅有明确依据才加 nonzero={"field":"明细数值列","rule":"零值排除条款ID"} '
    '或 aliases=[{"field":"明细属性","from":"原值","to":"统一值","rule":"明确同义条款ID"}]。'
    "两项只能放在 checks[i].expr.compare_by_key 内，与 pairs 同级。"
    "同一句列出的属性放入同一个 pairs。多条独立核对要求请用完整查询，明细值的别名由 if 表达式转换。"
    "这些 ID 必须同时写入本检查 rules。以上只用于检查，不改变其他取数或参与范围。"
)


def _invalid(reason):
    raise ProgramError("跨表属性核对失败，" + reason, owner="reference_mapping", kind="binding",
                       details={"failure_code": "invalid_attribute_comparison"})


def _object(value, required, optional=()):
    if (not isinstance(value, dict) or not set(required) <= value.keys()
            or value.keys() - set(required) - set(optional)):
        _invalid("需要字段 " + "、".join(required) + "，请核对是否漏写或多写了字段。")


def _pairs(mapping, left, right):
    if not isinstance(mapping, dict) or not mapping:
        _invalid("键和属性均须使用非空的字段对应表。")
    for a, b in mapping.items():
        if not isinstance(a, str) or not isinstance(b, str) or a not in left or b not in right:
            _invalid("对应表中的字段必须存在于绑定的数据集。")
    if len(set(mapping.values())) != len(mapping):
        _invalid("多个不同字段不能共用一个目标字段。")


def _authority(spec, ids, rules):
    rid = spec["rule"]
    if not isinstance(rid, str) or rid not in ids or not isinstance(rules[rid].get("quote"), str):
        _invalid("筛选或别名需要引用本检查 rules 中已登记的原文。")
    return rules[rid]["quote"].strip().removesuffix("。").strip()


def _physical_sheets(catalog, dataset, fields):
    sheets = set()
    if not isinstance(dataset.get("sources"), list) or not dataset["sources"]:
        _invalid("核对必须绑定实际数据来源。")
    for src in dataset["sources"]:
        if not isinstance(src, dict) or not isinstance(src.get("columns"), dict):
            _invalid("核对字段必须直接来自表格列。")
        sid = src.get("sheet")
        if not isinstance(sid, str) or sid not in catalog.sheets:
            _invalid("未找到要核对的实际表格。")
        sheet = catalog.sheets[sid]
        sheets.add((sheet.file, sheet.name))
        used = set()
        for name in fields:
            col = src["columns"].get(name)
            if isinstance(col, dict) and set(col) == {"column"}:
                col = col["column"]
            if not isinstance(col, str) or not re.fullmatch("[A-Z]{1,3}", col) or col in used:
                _invalid("键、筛选和核对字段须分别绑定不同的原件列，不能用常量或重复列。")
            used.add(col)
    return sheets


def _compatible(left, right, *, key=False):
    if not isinstance(left, dict) or not isinstance(right, dict) or not left.get("kind"):
        _invalid("请补充被核对字段的类型。")
    if (left["kind"] != right.get("kind")
            or left.get("unit", "raw") != right.get("unit", "raw")):
        _invalid("两表对应字段的类型或单位不一致，请先核实。")
    if key and (left.get("nullable") is not False or right.get("nullable") is not False):
        _invalid("核对键必须是非空字段，不能把空白作为同一对象。")


def _affirmative(rule):
    q = str(rule.get("quote", ""))
    return (rule.get("phase") == "reference_mapping"
            and re.search(r"核对|勾稽|比对|校验|保持一致|必须相等", q)
            and not re.search(r"不|无需|无须|免于|未|否|反对|例外|示例|举例|例如|仅供|可选|可核对|按需|如有|如果|若|暂|待确认|作废|草案|[?？]", q))


def _column_label(sheet, source, name):
    column = source["columns"][name]
    if isinstance(column, dict):
        column = column["column"]
    label = sheet.header_label(source, column_index_from_string(column), verify=True)
    if not label:
        _invalid("该字段没有可验证的真实表头。")
    return column, str(label).strip().translate(str.maketrans("（）：", "():"))


def _claim(rule):
    quote = rule["quote"].strip().removesuffix("。").translate(str.maketrans("（），", "(),"))
    physical = re.fullmatch(
        r"(?:经委托核对,)?[\w]{0,40}\((S[1-9][0-9]*)\)(.+)按同([\u4e00-\u9fff]{1,12})核对(?:一致)?", quote)
    listed = re.fullmatch(
        r"(?:当月|本期)?(?:各|每个)([\u4e00-\u9fff]{1,12}?)的([^与，。]+)与([^，。]+?)(?:核对|比对)(?:一致)?", quote)
    return physical, listed


def comparison_help(rules):
    # Never suggest the short form when the current material needs the
    # full query language, and keep other phases free of its syntax.
    return HELP if any(_affirmative(r) and any(_claim(r)) for r in rules.values()) else ""


def _required_attributes(catalog, main, detail, pairs, obligations):
    """Accept only clauses listing the complete attribute set on one side.

    Every other shape stays with the full expression author and reviewer.
    Merely citing a clause containing '核对' must not prove all its fields.
    """
    if len(obligations) != 1 or not _affirmative(obligations[0]):
        _invalid("每项简式检查需要一条独立明确的核对要求，筛选、别名和示例不能替代。")
    physical, listed = _claim(obligations[0])
    if physical:
        sid, fields, subject = physical.groups()
        claimed = {}
        for part in re.split(r"[、,和及](?=[A-Z]{1,3}列)", fields):
            item = re.fullmatch(r"([A-Z]{1,3})列(?:“([^”]+)”|「([^」]+)」|([\w:()]+))", part)
            if not item or item[1] in claimed:
                _invalid("原文的核对列未明确列全，请使用完整表达式。")
            claimed[item[1]] = item[2] or item[3] or item[4]
        for source in detail["sources"]:
            sheet = catalog.sheets[source["sheet"]]
            actual = dict(_column_label(sheet, source, name) for name in pairs.values())
            if sid != sheet.id or actual != claimed:
                _invalid("检查与原文明示的表号、列号或属性不一致，请按原文逐列核对。")
        return subject
    if listed:
        subject, fields, tab = listed.groups()
        requested = sorted(re.split(r"[、,和及]", fields))
        for source in detail["sources"]:
            sheet = catalog.sheets[source["sheet"]]
            if tab not in {sheet.name, sheet.name + "表", sheet.name + "明细"}:
                _invalid("原文指向的另一张表与实际选择的明细表不一致。")
        for source in main["sources"]:
            sheet = catalog.sheets[source["sheet"]]
            actual = sorted(_column_label(sheet, source, name)[1] for name in pairs)
            if requested != actual or len(set(actual)) != len(actual):
                _invalid("原文列举的核对项目与实际核对字段不一致，请检查遗漏或多出的属性。")
        return subject
    _invalid("简式要求原文列全核对属性和对象。其他句式请使用完整查询表达式并独立复核。")


def _nonzero(catalog, ds, spec, ids, rules, attributes, subject):
    return nonzero_condition(catalog, ds, spec["field"], _authority(spec, ids, rules), attributes, subject)


def nonzero_condition(catalog, ds, field, statement, attributes, subject):
    """Validate one complete statement against the real source and attribute set."""
    if (ds["fields"][field].get("kind") not in ("money", "number", "ratio")
            or ds["fields"][field].get("nullable") is not False):
        _invalid("排除零值必须指定实际、非空的数值字段，不能把空白当成零。")
    quote = statement.translate(str.maketrans("（），：＝", "(),:="))
    if re.search(r"例如|举例|示例|作废|草案|例外|除外|改为|不再|不为0|除非|如果|若|但|仅|或者|可能|不排除|暂不|待确认|并非|不是|否|反对|无需|错误|[?？。;；]", quote):
        _invalid("原文可能有其他适用条件，须按完整口径编制检查。")
    for source in ds["sources"]:
        sheet = catalog.sheets[source["sheet"]]
        col, label = _column_label(sheet, source, field)
        bare = re.sub(r"\([^()]*\)$", "", label)
        addresses = set(re.findall(r"(?<![A-Za-z0-9_])S[1-9][0-9]*(?![A-Za-z0-9_])", quote))
        # Scope exclusions, headcount and payout rules do not establish
        # exclusion from a reference check. Require an operative conclusion.
        names = "|".join(re.escape(t) for t in {label, bare} if t)
        match = re.fullmatch(
            rf"(?:受委托按《[^《》]+》[^,]*核对,)?[\w]{{0,40}}\({sheet.id}\){col}列[「“]?(?:{names})[」”]?"
            r"(?:为|等于|=)0(?:元)?(?:的)?(?:行|记录|明细)?,?(?:不计入\w{1,20},(?:亦|也|并)?)?"
            rf"(?:不参与|不参加)(?:同{re.escape(subject)}的(?P<targets>[^,]+?))?核对", quote)
        if addresses != {sheet.id} or not names or not match:
            _invalid("原文未明确同一张表、同一列的零值不参与本项核对，不能从其他统计范围套用。")
        if match["targets"]:
            labels = [_column_label(sheet, source, name)[1] for name in attributes]
            targets = re.split(r"[、及和]", match["targets"])
            matches = [[h for h in labels if len(t) >= 2 and h.endswith(t)] for t in targets]
            if (len(matches) != len(labels) or any(len(m) != 1 for m in matches)
                    or len({m[0] for m in matches}) != len(labels)):
                _invalid("零值排除的适用属性与实际核对项未逐一对应。")
    return {"op": "ne", "args": [{"field": field}, 0]}


def _alias_map(spec, ids, rules, ds):
    aliases = spec.get("aliases", [])
    if not isinstance(aliases, list):
        _invalid("别名必须逐条提供原文和转换方向。")
    result = {}
    for item in aliases:
        _object(item, ("field", "from", "to", "rule"))
        name, old, new = item["field"], item["from"], item["to"]
        if (not all(isinstance(s, str) and s.strip() and s.strip() == s for s in (name, old, new))
                or old == new or name in result or name not in spec["pairs"].values()
                or ds["fields"][name].get("kind") != "text"):
            _invalid("别名只适用于本次待核对的文本属性，且同一属性只允许一条明确映射。")
        quote = _authority(item, ids, rules)
        a, b = re.escape(old), re.escape(new)
        if not re.fullmatch(rf"(?:{a}即{b}|(?:{a}(?:与|和){b}|{b}(?:与|和){a})同义)", quote):
            _invalid("别名需要独立、完整的原文等价声明。")
        result[name] = (old, new)
    return result


def _lookup(dataset, match, field, *, where=None, alias=None):
    value = {"field": field}
    if alias:
        old, new = alias
        value = {"op": "if", "args": [{"op": "eq", "args": [value, old]}, new, value]}
    query = {"dataset": dataset, "aggregate": "unique", "value": value,
             "match": deepcopy(match), "duplicates": "identical", "empty": "error", "nulls": "error"}
    if where:
        query["where"] = deepcopy(where)
    return {"query": query}


def _verified_restatement(catalog, scope, detail, spec, rules, rid, subject):
    """Prove a second, answer-backed comparison against the same physical
    columns, same keys, same active row filter and same declared aliases.
    A second citation alone must never broaden a check or dismiss a rule.
    """
    from bonus_agent.reference_answer_evidence import _mapping
    from bonus_agent.reference_trial import _current_quote

    item = rules[rid]
    uid = item.get("unit")
    if (not isinstance(uid, str) or not uid.startswith("Rans_")
            or item.get("phase") != "reference_mapping" or len(detail["sources"]) != 1
            or "nonzero" in spec):
        return False
    block = catalog.blocks.get(uid, {})
    qid = uid[5:]
    if (not qid or block.get("where") != qid or block.get("authority", {}).get("id") != qid
            or item.get("source") != {"file": block.get("file"), "where": qid}):
        return False
    try:
        quote = _current_quote(catalog, rid, item).strip().removesuffix("。")
    except (KeyError, TypeError, ValueError, AttributeError):
        return False
    if not re.fullmatch(r"(?:比较|核对|比对)有效明细的[^，,。；;]+", quote):
        return False
    sentences = [s.strip() for s in block["text"].split("。") if s.strip()]
    claimed = [s for s in sentences if quote in re.split("[，,]", s)]
    source, = detail["sources"]
    filters = source.get("skip")
    if len(claimed) != 1 or not isinstance(filters, list) or len(filters) != 1:
        return False
    skip = filters[0]
    if not isinstance(skip, dict) or skip.get("values") != [0] or isinstance(skip["values"][0], bool):
        return False
    fields = [name for name, col in source["columns"].items() if col == skip.get("column")]
    if len(fields) != 1 or fields[0] in {*spec["by"], *spec["pairs"].values()}:
        return False
    evidence = []
    for ref in skip.get("rules", []):
        rule = rules.get(ref)
        if not rule or rule.get("unit") != uid or rule.get("source") != item["source"]:
            continue
        try:
            text = _current_quote(catalog, ref, rule)
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        for sentence in sentences:
            if sentence not in text:
                continue
            try:
                nonzero_condition(catalog, detail, fields[0], sentence, list(spec["pairs"].values()), subject)
            except ProgramError:
                continue
            evidence.append(sentence)
    if len(evidence) != 1:
        return False
    trial = {"subject": subject, "nonzero_statement": evidence[0]}
    proposal = {**spec, "aliases": spec.get("aliases", [])}
    verified = _mapping(claimed[0], catalog, scope, detail, proposal, trial, rules)
    return bool(verified and "attributes" in verified and verified["alias"] == bool(proposal["aliases"]))


def _comparison_subject(catalog, scope, main, detail, spec, rules, ids):
    anchors = [r for r in ids if _affirmative(rules[r]) and any(_claim(rules[r]))]
    if len(ids) == 2 and len(anchors) == 1:
        subject = _required_attributes(catalog, main, detail, spec["pairs"], [rules[anchors[0]]])
        other = next(r for r in ids if r != anchors[0])
        if _verified_restatement(catalog, scope, detail, spec, rules, other, subject):
            return subject
    if len(ids) != 1:
        _invalid("简式需一条列全字段的核对原文。其他要求无法逐一证实，请改用完整查询并保留全部依据。"
                 "将别名放在明细查询的 value 条件中，按原文处理有效行。")
    return _required_attributes(catalog, main, detail, spec["pairs"], [rules[i] for i in ids])


def _normal_comparison(check):
    # Attach only unambiguous options to the single shorthand operation.
    # Do not mutate the proposed checks until all of them compile.
    candidate = deepcopy(check)
    expr = candidate["expr"]
    spec = expr["compare_by_key"]
    if not isinstance(spec, dict):
        _invalid("compare_by_key 必须为对象。")
    for option in ("aliases", "nonzero"):
        for parent in (expr, candidate):
            if option in parent:
                if option in spec or not parent[option]:
                    _invalid(f"{option} 只能写一次，放在 expr.compare_by_key 内，不能留空或冲突。")
                spec[option] = parent.pop(option)
    return candidate


def _compile(catalog, scope, datasets, rules, check):
    _object(check["expr"], ("compare_by_key",))
    spec = check["expr"]["compare_by_key"]
    _object(spec, ("dataset", "by", "pairs"), ("nonzero", "aliases"))
    ids = check.get("rules")
    if (not isinstance(ids, list) or not ids or not all(isinstance(i, str) and isinstance(rules.get(i), dict) for i in ids)
            or not any(rules[i].get("phase") == "reference_mapping" for i in ids)):
        _invalid("检查需引用有效的参考表核对条款。")
    primary = scope["population"]
    name = spec["dataset"]
    if not isinstance(name, str) or name not in datasets or name == primary["dataset"] or name.startswith("$"):
        _invalid("请使用已绑定的另一张明细表的 ID，不要用物理表号代替数据集。")
    ds = datasets[name]
    main = datasets[primary["dataset"]]
    if not all(isinstance(d, dict) and isinstance(d.get("fields"), dict) for d in (main, ds)):
        _invalid("请提供有效的主表和明细表字段。")
    _pairs(spec["by"], ds["fields"], primary["keys"])
    if set(spec["by"].values()) != set(primary["keys"]):
        _invalid("缺少主键，必须按完整对象键逐项核对。")
    _pairs(spec["pairs"], main["fields"], ds["fields"])
    if set(spec["pairs"]) & set(primary["keys"]) or set(spec["pairs"].values()) & set(spec["by"]):
        _invalid("关联键不能再次用作被核对属性。")
    for ref, key in spec["by"].items():
        _compatible(main["fields"].get(key), ds["fields"][ref], key=True)
    for left, right in spec["pairs"].items():
        _compatible(main["fields"][left], ds["fields"][right])
    attrs = list(spec["pairs"].values())
    fields = [*spec["by"], *attrs]
    if "nonzero" in spec:
        _object(spec["nonzero"], ("field", "rule"))
        field = spec["nonzero"]["field"]
        if not isinstance(field, str) or not isinstance(ds["fields"].get(field), dict):
            _invalid("排除零值需引用明细表上已定义的独立字段。")
        fields.append(field)
    if _physical_sheets(catalog, main, [*primary["keys"], *spec["pairs"]]) & _physical_sheets(catalog, ds, fields):
        _invalid("主表与明细表必须来自不同的原始工作表。")
    aliases = _alias_map(spec, ids, rules, ds)
    modifiers = {item["rule"] for item in spec.get("aliases", [])}
    if "nonzero" in spec:
        modifiers.add(spec["nonzero"]["rule"])
    subject = _comparison_subject(catalog, scope, main, ds, spec, rules, [i for i in ids if i not in modifiers])
    where = _nonzero(catalog, ds, spec["nonzero"], ids, rules, attrs, subject) if "nonzero" in spec else None
    match = {ref: {"key": key} for ref, key in spec["by"].items()}
    comparisons = []
    for left, right in spec["pairs"].items():
        comparisons.append({"op": "eq", "args": [
            _lookup("$project", {}, left),
            _lookup(name, match, right, where=where, alias=aliases.get(right)),
        ]})
    return comparisons[0] if len(comparisons) == 1 else {"op": "and", "args": comparisons}


def compile_comparisons(catalog, scope, datasets, rules, checks):
    """Expand all or none. Checks remain subject to normal review and execution."""
    replacements = []
    for check in checks:
        expr = check.get("expr") if isinstance(check, dict) else None
        if isinstance(expr, dict) and "compare_by_key" in expr:
            cid = check.get("id")
            if not isinstance(cid, str) or not cid.strip() or sum(
                isinstance(c, dict) and c.get("id") == cid for c in checks
            ) != 1:
                _invalid("每项跨表核对必须有独立的检查 ID。")
            clean = _normal_comparison(check)
            replacements.append((check, _compile(catalog, scope, datasets, rules, clean)))
    for check, compiled in replacements:
        check.pop("aliases", None)
        check.pop("nonzero", None)
        check["expr"] = compiled
    return [c.get("id") for c, _ in replacements]
