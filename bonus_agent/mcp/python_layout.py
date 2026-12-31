"""Output ownership and lineage for agent-generated tabular calculations.

A snapshot may carry diagnostics; only inputs, dimensions and calculated fields
belong in a live table. No inference from a customer's column labels.
"""

from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
from unicodedata import normalize
from bonus_core.calculator.tables import require


def metadata(rows, key):
    """Retain descriptive text and composite-key components, never stray measures."""
    seen = False
    numeric = False
    component = True
    for r in rows:
        v = r.get(key)
        if v is None or v == "":
            continue
        seen = True
        text = str(v).strip()
        try:
            Decimal(text.replace(",", "").rstrip("%％"))
            numeric = True
        except InvalidOperation:
            pass
        component &= isinstance(v, str) and len(text) >= 2 and text.isdecimal() and text in str(r["key"])
    return seen and (not numeric or component)


def ownership(data, pc, sc, nodes, deps, order, share_refs, references):
    cfg = data["excel"]
    pr, sh = data["projects"], data.get("shares", [])
    dimensions = cfg.get("dimensions", [])
    require(
        isinstance(dimensions, list) and all(isinstance(x, str) and x in pc for x in dimensions),
        "dimensions 应为项目标识或描述列名列表",
    )
    required = set(nodes) | set(cfg.get("totals", [])) | {cfg.get("period")} | set(dimensions)
    inputs = set().union(*(fields for _, fields in nodes.values())) - set(nodes)
    required |= inputs | set(references)
    visible = [k for k in pc if k in required or metadata(pr, k)]
    shares = [k for k in sc if k in share_refs or metadata(sh, k)]
    widths = Counter()
    by_proj = defaultdict(Counter)
    for s in sh:
        by_proj[s["key"]][s["role"]] += 1
    for counts in by_proj.values():
        widths |= counts
    roles = [(r, n) for r, count in widths.items() for n in range(1, count + 1)]
    headers = ["项目编号", "项目金额", *visible]
    for role, n in roles:
        stem = role + (f" {n}" if widths[role] > 1 else "")
        headers.extend([stem + " 姓名", stem + " 金额"])
    if sh:
        headers.append("分配核对差额")

    def unique(seq):
        seen = {}
        for k in seq:
            token = "".join(normalize("NFKC", k).split()).casefold()
            require(bool(token) and token not in seen, f"导出列重名 {k}，请去掉重复指标或明确不同含义")
            seen[token] = k

    unique(headers)
    unique(
        ["人员编号", "项目编号", "角色", "姓名或去向", "类别", "分配原值", "逐行舍入", *shares]
        + (["关联期间"] if cfg.get("period") else [])
    )
    require(len(headers) <= 16384, "项目列数超出 Excel 范围，请减少不必要的角色拆分")
    return dict(
        pc=visible,
        sc=shares,
        roles=roles,
        headers=headers,
        excluded={
            "projects": [k for k in pc if k not in visible],
            "shares": [k for k in sc if k not in shares],
        },
        dependencies={k: sorted(nodes[k][1]) for k in order},
        affected={k: [field for field in order if k in deps[field]] for k in sorted(inputs)},
        references=references,
    )
