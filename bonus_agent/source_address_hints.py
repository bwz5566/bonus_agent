"""Advice only. A column address never proves a financial rule by itself."""

import re


SCOPE_ADVICE = (
    "核对 source_binding_requirements。如果本节点实际读取了其中明确指定的表和列，"
    "请在对应的真实数据集及字段的 rules 引用该条款 ID。来源约束可由主表或参考表承担，"
    "不另建重复表。仅表名或列号相同不能证明用途、期间和口径相同，核对原文后再引用。"
)
REFERENCE_ADVICE = (
    "若答复指定的全部列已在 already_bound 的同一原表，禁止再建相同列的投影来补 ID。"
    "原文确需与另一来源核对时，用 checks 针对入选对象核对真实取值，引用相关取数与核对条款。"
    "键只用实际身份字段。区分入选对象到明细的核对和要求所有明细反向匹配，不能因表外行删除项目。"
    "同名列按已确认的原件列号逐项核对。仅有部分明细匹配不等于每个项目都已验证。"
    "checks 内比较两侧的 query。主对象用 $project，另一侧用真实表 ID 并以完整对象键 match，"
    "业务有效行筛选放 where。多行明细不以项目键去重。属性一致性可用 unique + duplicates=identical，"
    "必须匹配时用 empty=error。只有已明确的别名才能等同。不能为补引用增设未经授权的金额口径。"
)


def addressed_rules(requirements):
    """Recognize one explicitly named sheet and literal column references only."""
    if not isinstance(requirements, dict):
        return {}
    result = {}
    for rid, item in requirements.items():
        if not isinstance(item, dict) or not isinstance(rid, str):
            continue
        text = item.get("quote")
        if not isinstance(text, str) or not rid.startswith("Rans_"):
            continue
        sheets = set(re.findall(r"(?<![A-Za-z0-9_])S[1-9][0-9]*(?![A-Za-z0-9_])", text))
        columns = re.findall(r"(?<![A-Za-z0-9_])([A-Z]{1,3})\s*列", text)
        if len(sheets) != 1 or not columns:
            continue
        if re.search(r"例如|示例|假设|备选|可能|不取|不要|不得|不使用|而非|作废|如果|若|或|另见|[A-Z]\s*[-~至到:：]\s*[A-Z]", text):
            continue
        result[rid] = (next(iter(sheets)), list(dict.fromkeys(columns)))
    return result


def matched_addresses(datasets, addresses, *, prior=False):
    """Locate unlinked columns in ONE physical producer. Never combine sheets or edit the candidate."""
    if not addresses or not isinstance(datasets, dict):
        return {}
    matches = {}
    for rid, (sheet, columns) in addresses.items():
        found = []
        for name, ds in datasets.items():
            if not isinstance(ds, dict) or not isinstance(ds.get("fields"), dict):
                continue
            sources = ds.get("physical_bindings" if prior else "sources")
            if not isinstance(sources, list) or len(sources) != 1 or not isinstance(sources[0], dict):
                continue
            source = sources[0]
            raw = source.get("columns")
            if source.get("sheet") != sheet or not isinstance(raw, dict):
                continue
            by_col = {c: [f for f, col in raw.items() if col == c and f in ds["fields"]] for c in columns}
            if any(len(fields) != 1 for fields in by_col.values()):
                continue
            fields = {c: fs[0] for c, fs in by_col.items()}
            linked = _cites(ds, rid) or all(_cites(ds["fields"][f], rid) for f in fields.values())
            found.append((linked, {"dataset": name, "sheet": sheet, "columns": fields}))
        if len(found) == 1 and not found[0][0]:
            matches[rid] = found[0][1]
    return matches


def _cites(item, rid):
    return isinstance(item, dict) and isinstance(item.get("rules"), list) and rid in item["rules"]


REFERENCE_QUERY_HELP = (
    "仅在原文要求额外核对时写 checks。以下是引擎合法的单项属性相等检查示例，"
    "query、empty、nulls 都是协议字段。请按实际原件替换示例名、对象键、有效行、空值和重复策略。"
    '{"op":"eq","args":['
    '{"query":{"dataset":"$project","match":{},"aggregate":"unique","value":{"field":"属性"},'
    '"duplicates":"identical","empty":"error","nulls":"error"}},'
    '{"query":{"dataset":"明细表","match":{"关联列":{"key":"主键"}},"aggregate":"unique",'
    '"value":{"field":"明细属性"},"duplicates":"identical","empty":"error","nulls":"error"}}]}'
    "实际为复合键时 match 须列出全部键，范围筛选用 where。每个属性用独立检查，禁止 tuple。"
    "count/exists 是 aggregate 值，不取 value。其他聚合如 sum 必须取 value。"
    "不得为让核对通过而改变原始列、添加未经明确的别名或忽略不匹配的对象。"
)
