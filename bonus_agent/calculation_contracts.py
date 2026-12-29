"""Reply contracts for the host Agent. All candidate sets come from this request.

The calculator still verifies the actual joins, arithmetic and funding invariants.
These checks run earlier, before accepting a model answer as a reusable step.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

from .calculation_expression import expression


class InvalidReply(ValueError):
    def __init__(self, field, reason):
        self.field = field
        self.reason = reason
        super().__init__(f"{field or '回复'}：{reason}")


class FieldErrors(InvalidReply):
    """A repair boundary. None permits replacing a whole invalid field, never its siblings."""
    def __init__(self, faults):
        self.faults = faults
        self.editable = {}
        for fault in faults:
            field, key = fault["field"], fault.get("key")
            if key is None:
                self.editable[field] = None
            else:
                keys = self.editable.setdefault(field, [])
                if keys is not None and key not in keys:
                    keys.append(key)
        reasons = list(dict.fromkeys(item["reason"] for item in faults))
        first = " ".join(reasons[:3])
        super().__init__(", ".join(self.editable), f"发现 {len(faults)} 处问题。{first}")

    def rejected(self, proposal):
        result = {}
        for field, keys in self.editable.items():
            value = proposal.get(field)
            result[field] = value if keys is None else {k: value.get(k) for k in keys}
        return result

    def merge(self, proposal, raw):
        """Accept sparse fixes and identical echoes. A failed merge is atomic."""
        def locked(a, b):
            # JSON true and 1 must not compare equal.
            import json
            return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)

        expect(isinstance(raw, dict) and self.editable.keys() <= raw.keys(),
               self.field, "请在同一回复中提交全部待修字段。")
        for field in raw.keys() - self.editable.keys():
            expect(field in proposal and locked(raw[field], proposal[field]), self.field,
                   "不要改动已核对的其他字段。")
        combined = dict(proposal)
        for field, keys in self.editable.items():
            value = raw[field]
            if keys is not None:
                expect(isinstance(value, dict), field, "请按编号提交修订。")
                required = {f["key"] for f in self.faults if f["field"] == field and f["kind"] != "unknown"}
                expect(required <= value.keys(), field, "修订不能删掉待核对项。")
                kept = {k: v for k, v in proposal[field].items() if k not in keys}
                for k in value.keys() - set(keys):
                    expect(k in kept and locked(value[k], kept[k]), field, f"不能改动已保留的 {k}。")
                value = {**kept, **value}
            combined[field] = value
        return combined


class ScopeError(InvalidReply):
    """Keep all affected metrics together so a repair can preserve unrelated definitions."""
    def __init__(self, defects):
        self.defects = defects
        example = next(iter(defects.values()))
        super().__init__("metrics", f"{example} 共 {len(defects)} 个指标需要核对。")


def expect(ok, field, reason):
    if not ok:
        raise InvalidReply(field, reason)


def text(value):
    return isinstance(value, str) and bool(value.strip())


def names(values):
    return isinstance(values, list) and all(map(text, values)) and len(values) == len(set(values))


def member(field, value, options):
    if not text(value) or value not in options:
        choices = "、".join(str(k)[:44] for k in list(options)[:12])
        expect(
            False, field, f"收到 {str(value)[:72]}，应从本步骤的候选中选取（{choices or '没有可用候选'}）。"
        )


def match_keys(field, actual, expected):
    expect(isinstance(actual, dict), field, "必须按编号返回对象。")
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    expect(not missing and not extra, field, f"缺少 {missing[:8]}，多出 {extra[:8]}，请逐项对应。")


def formula(field, value):
    expect(text(value), field, "需要表达式文本。")
    try:
        return expression(value)
    except (ValueError, TypeError, ArithmeticError, RecursionError) as exc:
        raise InvalidReply(field, f"公式语法有误，{str(exc)[:155]}") from exc


def need(a, spec):
    for key, kind in spec.items():
        expect(key in a, key, "缺少必填项。")
        v = a[key]
        if kind is str:
            expect(text(v), key, "需要非空文字。")
        else:
            expect(
                type(v) is kind,
                key,
                "需要" + {dict: "对象", list: "列表", int: "整数", bool: "布尔值"}[kind] + "。",
            )


# Only the current node's fields and options are used in a correction.
SCHEMAS = {}


def declare(nodes, **fields):
    for node in nodes.split():
        if node in SCHEMAS:
            raise ValueError(node)
        SCHEMAS[node] = fields


declare("agent_plan", action=str, pages=list, purpose=str, pins=dict)
declare("semantic_checks", units=list, groups=list, axes=list, examples=list)
declare("course_correct", action=str, ref=str, reason=str)
declare("evaluate_options", action=str, option=str, refs=list, reason=str, pages=list)
declare("bind coverage", tables=dict, primary=str, keys=list)
declare("bind_fix", tables=dict)
declare(
    "choose_sources",
    primary=list,
    budget_group=str,
    budget_account=str,
    reserve=str,
    arrears=str,
    freeze=str,
    profit=str,
    origin=str,
    roster=str,
    evidence=str,
)
declare("align_tables align_only_candidates", align=dict, unused=list, evidence=str)
declare("align_choice", choices=list, proof=str)
declare("source_metrics grouped_inputs", where=str, metrics=dict)
declare("missing_inputs input_review columns grouped_metrics", metrics=dict)
declare("verify_relations line_aggregates line_grouping", metrics=dict, proof=str)
declare("join_check", metrics=dict)
declare("revise")
declare("ladders", schedules=dict)
declare("compute_metrics", metrics=dict, amount=str, digits=int)
declare("lookup_columns", links=dict, proof=str)
declare("bind_rates", map=dict)
declare("project_contract", supported=bool, proof=str)
declare("review_probe", reason=str, view=str, tests=list)
declare("report_layout",mode=str)
declare("physical_classification", categories=dict, coefficients=dict, proof=str)
declare("line_keys", links=list, joins=str)
declare("line_inputs", where=str, fields=dict, metrics=dict)
declare("line_dimensions", metrics=dict, base=str, tables=list, outputs=list, rounding=dict, evidence=str)
declare("line_rate", columns=dict, categories=dict, bands=dict, proof=str)
declare("line_axes", categories=dict)
declare("supplemental_rates", assignments=dict, proof=str)
declare("exception_scope", outputs=list, proof=str)
declare("unlisted_combination", predicate=str, proof=str)
declare("obligation_classification obligation_funding obligation_fallback", patch=dict, checked=str)
declare("endpoints", end=str, metrics=dict, proof=str)
declare("layout", metrics=dict, columns=dict, sheets=list)
declare("check_layout layout_refs", metrics=dict, mapping=dict)
declare("subtotal_types", balances=dict, evidence=str)
declare("role_rates", rates=dict, proof=str)
declare("role_dimensions", dimensions=list, why=str)
declare("axis_meaning", field=str, reason=str, true=str, false=str)
declare("axis_counterexample", field=str, proof=str, columns=dict)
declare("role_cells", tables=dict, map=dict, proof=str)
declare("allocation", members=dict, rounding=dict)
declare("adjudicate_basis adjudicate_allocation", action=str, evidence=str, quote=str)
declare(
    "independent_basis independent_allocation final_verdict_basis final_verdict_allocation",
    version=str,
    verdict=str,
    evidence=list,
    issues=list,
)

REVIEW = ("independent_", "final_verdict_")
OPTIONAL = {"axis_counterexample", "axis_meaning", "role_dimensions"}
COL_TYPES = {"id", "month", "money", "date", "text", "number", "ratio", "marker"}
EDITABLE = {"where", "metrics", "schedules", "digits", "amount", "gross", "net", "holds", "drop", "checks"}


def check_binding(a, p):
    tables = a["tables"]
    for alias, table in tables.items():
        expect(text(alias) and isinstance(table, dict), "tables", "表别名和定义无效。")
        expect("parts" not in table or set(table) == {"parts"}, "tables", f"{alias} 合并表只需填写 parts。")
        parts = table.get("parts", [table])
        expect(isinstance(parts, list) and parts, "tables", f"{alias} 未提供来源。")
        for part in parts:
            expect(isinstance(part, dict), "tables", f"{alias} 的来源格式不正确。")
            expect(
                not set(part) - {"fields", "source", "header", "start", "end"},
                "tables",
                f"{alias} 含未定义的绑定选项。",
            )
            source = part.get("source")
            member("tables", source, p["sheets"])
            sheet = p["sheets"][source]
            cols = {c[0] for c in sheet.get("columns", [])}
            if sheet.get("rows"):
                cols.update(range(1, len(sheet["rows"][0]) + 1))
            fields = part.get("fields")
            expect(isinstance(fields, dict) and fields, "tables", f"{alias} 需要字段映射。")
            for name, pair in fields.items():
                expect(
                    text(name)
                    and isinstance(pair, list)
                    and len(pair) == 2
                    and type(pair[0]) is int
                    and pair[0] > 0
                    and (not cols or pair[0] in cols)
                    and text(pair[1])
                    and pair[1] in COL_TYPES,
                    "tables",
                    f"{source}「{sheet.get('sheet', '')}」的 {name} 需要真实列号与有效类型，收到 {str(pair)[:75]}。",
                )
            for key in ("header", "start", "end"):
                if key in part:
                    expect(
                        type(part[key]) is int and part[key] > 0, "tables", f"{alias} 的 {key} 要用正整数。"
                    )
    if "primary" in p and "tables" in p:
        tables = {**p["tables"], **tables}
        primary, keys = p["primary"], p["keys"]
    else:
        primary, keys = a["primary"], a["keys"]
    member("primary" if "primary" in a else "tables", primary, tables)
    expect(names(keys), "keys", "分组键应为无重复的字段名列表。")
    main = tables[primary]
    if keys != ["$row"]:
        for key in keys:
            member("keys" if "keys" in a else "tables", key, main.get("parts", [main])[0]["fields"])


def scope_faults(tree, keys, tables, primary, row=None):
    """Walk compiled expressions, distinguishing the query row from the output group."""
    if not isinstance(tree, dict):
        return
    if "field" in tree:
        name = tree["field"]
        if row is None:
            if name in keys:
                yield f"「{name}」是分组列，请读取本组的值，不能随意选一条明细。"
            else:
                yield f"直接取了明细列「{name}」，一组可能有多行。请按原文汇总，或先核实组内只有一个值。"
        elif row in tables and name not in tables[row]:
            yield f"表「{row}」没有绑定列「{name}」。"
    elif "key" in tree and tree["key"] not in keys:
        yield f"「{tree['key']}」不是分组列。可用分组列为 {'、'.join(keys)}。"
    elif "query" in tree:
        query = tree["query"]
        source = query["dataset"]
        if source in ("$project", "$population"):
            source = primary
        if tables and source not in tables:
            yield f"查询表「{source}」尚未绑定。"
        for name, value in query["match"].items():
            if source in tables and name not in tables[source]:
                yield f"表「{source}」没有匹配列「{name}」。"
            yield from scope_faults(value, keys, tables, primary)
        for name in ("value", "where"):
            yield from scope_faults(query.get(name), keys, tables, primary, source)
    else:
        for value in tree.get("args", []):
            yield from scope_faults(value, keys, tables, primary, row)


def check_scope(a, packet):
    keys = packet.get("key_fields", packet.get("keys"))
    if not keys or keys == ["$row"]:
        return
    primary = packet.get("primary") or "$main"
    tables = packet.get("column_names", {})
    for alias, parts in packet.get("tables", {}).items():
        if isinstance(parts, list) and parts and isinstance(parts[0], dict) and "columns" in parts[0]:
            tables = {**tables, alias: parts[0]["columns"]}
    if a.get("where"):
        fault = next(scope_faults(formula("where", a["where"]), keys, tables, primary, primary), None)
        expect(not fault, "where", fault)
    defects = {}
    for name, (label, code, *_) in a.get("metrics", {}).items():
        faults = set(scope_faults(formula("metrics", code), keys, tables, primary))
        if faults:
            defects[name] = f"「{label}」" + " ".join(sorted(faults))
    if defects:
        raise ScopeError(defects)


def check_metrics(a, field="metrics"):
    metrics = a.get("metrics", {})
    expect(isinstance(metrics, dict), field, "需要指标字典。")
    faults = []
    for key, desc in metrics.items():
        try:
            expect(text(key) and isinstance(desc, list) and len(desc) == 3 and all(map(text, desc)),
                   field, "需要名称、算式和原文依据。")
            formula(field, desc[1])
        except InvalidReply as exc:
            faults.append(dict(field=field, key=key, reason=f"指标 {key}，{exc.reason}", kind="formula"))
    if faults:
        if field == "metrics":
            # Nothing to preserve inside a wholly invalid dictionary. Aliases
            # themselves can be wrong, so rebuild this field and check again.
            if len(faults) == len(metrics):
                for fault in faults:
                    fault["key"] = None
            raise FieldErrors(faults)
        raise InvalidReply(field, " ".join(x["reason"] for x in faults))
    for key in ("where", "amount", "gross", "net"):
        if key in a:
            expect(text(a[key]), key, "需要非空名称或表达式。")
    if "where" in a:
        formula("where", a["where"])
    if "digits" in a:
        expect(type(a["digits"]) is int and 0 <= a["digits"] <= 8, "digits", "保留位数需为 0 至 8 的整数。")
    if "drop" in a:
        expect(
            names(a["drop"]) and not set(a["drop"]).intersection(metrics), "drop", "删除清单应与修订项互斥。"
        )
    if "holds" in a:
        expect(
            isinstance(a["holds"], dict) and all(map(text, a["holds"].values())),
            "holds",
            "扣款需要指标到名称的对应。",
        )
    if "checks" in a:
        expect(isinstance(a["checks"], dict), "checks", "检查项需要以名称为键。")
        for key, check in a["checks"].items():
            expect(
                text(key) and isinstance(check, list) and len(check) == 2 and text(check[1]),
                "checks",
                "每个核对项需给出 [表达式, 原因]。",
            )
            formula("checks", check[0])


def verify_dependencies(metrics, previous, field="metrics"):
    """Only check closed sets. Open stages may explicitly ask for a missing input."""
    known = set(previous) | set(metrics)

    def dependencies(tree):
        if isinstance(tree, dict):
            if set(tree) == {"ref"}:
                yield tree["ref"]
            for item in tree.values():
                yield from dependencies(item)
        elif isinstance(tree, list):
            for item in tree:
                yield from dependencies(item)

    pending = {}
    for code, desc in metrics.items():
        needed = set(dependencies(formula(field, desc[1])))
        unknown = needed - known
        expect(not unknown, field, f"指标 {code} 引用了未定义的 {sorted(unknown)[:6]}，请核对已有代号。")
        pending[code] = needed.intersection(metrics)
    while pending:
        ready = {k for k, values in pending.items() if not values}
        expect(ready, field, f"指标存在循环依赖，请检查 {list(pending)[:6]}。")
        pending = {k: deps - ready for k, deps in pending.items() if k not in ready}


def check_steps(schedules):
    expect(isinstance(schedules, dict), "schedules", "需要分档定义。")
    for name, table in schedules.items():
        expect(
            isinstance(table, dict)
            and table.get("method") in ("whole", "progressive")
            and table.get("negative") in ("zero", "signed", "error")
            and table.get("below", "error") in ("first", "zero", "error")
            and not set(table) - {"method", "negative", "below", "source", "steps"}
            and text(table.get("source"))
            and isinstance(table.get("steps"), list)
            and table["steps"],
            "schedules",
            f"{name} 请核对阶梯类型、负数处理、来源及档位。",
        )
        last = None
        for row in table["steps"]:
            expect(
                isinstance(row, list) and len(row) == 3 and type(row[2]) is bool,
                "schedules",
                f"{name} 需要 [下界, 费率, 是否含下界]。",
            )
            try:
                low, rate = Decimal(str(row[0])), Decimal(str(row[1]))
            except InvalidOperation as exc:
                raise InvalidReply("schedules", f"{name} 的下界或费率不是数字。") from exc
            expect(
                low.is_finite()
                and rate.is_finite()
                and (
                    low > last
                    if last is not None
                    else row[2] and (table["method"] != "progressive" or low == 0)
                ),
                "schedules",
                f"{name} 档位边界须递增，首档须含下界。",
            )
            last = low


def check_dimensions(a, p):
    ids = a["tables"]
    expect(names(ids) and ids, "tables", "请选择本步需要的费率表编号，不能重复。")
    for key in ids:
        member("tables", key, p["grids"])
    original = p["initial"]["metrics"]
    expect(not set(a["metrics"]).intersection(original), "metrics", "已有取数指标不能被覆盖。")
    member("base", a["base"], {**original, **a["metrics"]})
    expect(
        a["outputs"]
        and all(isinstance(c, dict) and text(c.get("name")) and text(c.get("axis")) for c in a["outputs"]),
        "outputs",
        "每项结果需要名称与分类维度。",
    )
    expect(names([c["name"] for c in a["outputs"]]), "outputs", "同名项目请先核对是否为同一个输出。")


def check_line_keys(a, p):
    chosen = set()
    for entry in a["links"]:
        expect(
            isinstance(entry, dict) and entry.get("primary") == p["main"], "links", "主表别名与本次主表不符。"
        )
        alias = entry.get("other")
        member("links", alias, p["initial_bindings"])
        expect(alias not in chosen, "links", f"{alias} 重复指定了明细关联。")
        chosen.add(alias)
        src = p["initial_bindings"]
        pairs = [
            x
            for x in p["proven_links"]
            if x["primary"] == src[p["main"]][0]["source"] and x["other"] == src[alias][0]["source"]
        ]
        i = entry.get("index")
        expect(
            len(pairs) == 1 and type(i) is int and 1 <= i <= len(pairs[0]["verified_one_to_one"]),
            "links",
            f"{alias} 第 {i} 个组合不在已逐行验证的一一对应组合内。",
        )


class Findings:
    """Collect independent shape, membership and semantic errors in a single pass."""
    def __init__(self, answer):
        self.answer = answer
        self.faults = []

    def add(self, field, key, kind, reason):
        self.faults.append(dict(field=field, key=key, kind=kind, reason=reason))

    def entries(self, field, keys):
        data = self.answer.get(field)
        if not isinstance(data, dict):
            self.add(field, None, "shape", f"{field} 需要按编号给出对应关系。")
            return {}
        for key in sorted(data.keys() - set(keys)):
            self.add(field, key, "unknown", f"{field} 多出原表没有要求的编号 {key}。")
        for key in keys:
            if key not in data:
                self.add(field, key, "missing", f"{field} 缺少 {key}。")
        return {key: data[key] for key in keys if key in data}

    def finish(self):
        if self.faults:
            raise FieldErrors(self.faults)


def check_rate(a, p):
    from .calculation_semantics import enforce_axes
    report = Findings(a)

    def condition(field, key, expr):
        try:
            formula(field, expr)
            if p.get("required_axes"):
                enforce_axes(expr, p["required_axes"], p["metrics"], field, complete=False)
        except InvalidReply as exc:
            report.add(field, key, "condition", f"{key or field} {exc.reason}")

    for code, col in report.entries("columns", p["columns"]).items():
        allowed = p["columns"][code]["allowed_columns"]
        if type(col) is not int or str(col) not in allowed:
            report.add("columns", code, "column", f"{code} 必须使用实际可选列号 {list(allowed)}。")
    for code, group in report.entries("bands", p["columns"]).items():
        rows = {key for item in p["choices"].values() if item["table"] == code for key in item["bands"]}
        try:
            match_keys("bands", group, rows)
        except InvalidReply as exc:
            report.add("bands", code, "rows", f"{code} {exc.reason}")
            continue
        for cond in group.values():
            if type(cond) is not bool:
                condition("bands", code, cond)
    for key, expr in report.entries("categories", p["choices"]).items():
        condition("categories", key, expr)
    if "zero_text" in a and not (isinstance(a["zero_text"], list) and all(map(text, a["zero_text"]))):
        report.add("zero_text", None, "shape", "需要逐字列出的原文列表。")
    if a.get("zero_when") is not None and a["zero_when"] is not False:
        condition("zero_when", None, a["zero_when"])
    if not text(a.get("proof")):
        report.add("proof", None, "shape", "请给出原表对应依据。")
    report.finish()


def check_roles(a, p):
    match_keys("map", a["map"], p["groups"])
    for code, cfg in a["tables"].items():
        member("tables", code, p["source"])
        expect(
            isinstance(cfg, dict) and cfg.get("unit") in ("raw", "percent"), "tables", "需说明本表比例单位。"
        )
        match_keys("tables", cfg.get("roles"), p["roles"])
        limit = len(p["source"][code]["rows"])
        for row in cfg["roles"].values():
            expect(type(row) is int and 1 <= row <= limit, "tables", f"{code} 角色行号超出 1 至 {limit}。")
    for group, row in a["map"].items():
        expect(isinstance(row, dict), "map", "需逐组选择表和列。")
        member("map", row.get("table"), a["tables"])
        columns = p["source"][row["table"]]["columns"]
        axis = p.get("fixed_axis")
        if axis:
            # The host has verified the headings in both directions. The model
            # sees the literal heading, and lock_columns derives its position.
            label = p["groups"][group].get(axis["field"])
            if len(columns) == 1:
                index = 1
            else:
                expect(label in (axis["true"], axis["false"]) and columns.count(label) == 1,
                       "map", f"{group} 对应列名未在所选表中唯一匹配。")
                index = columns.index(label) + 1
            if "column" in row:
                expect(type(row["column"]) is int and row["column"] == index,
                       "map", f"{group} 列号与已核实的列名不一致，请按约定省略 column。")
        else:
            expect(
                type(row.get("column")) is int and 1 <= row["column"] <= len(columns),
                "map",
                f"角色比例列超出 1 至 {len(columns)}。",
            )
        opts = row.get("options", {})
        expect(
            isinstance(opts, dict)
            and all(k in p["roles"] and type(v) is int and v >= 1 for k, v in opts.items()),
            "map",
            "多值单元格需按角色指定选项序号。",
        )


def check_people(a, p):
    match_keys("members", a["members"], p["roles"])
    for role, row in a["members"].items():
        expect(isinstance(row, dict), "members", f"{role} 需要人员归属设置。")
        kind = row.get("kind")
        if kind == "pending":
            expect(text(row.get("label")), "members", f"{role} 需要标明待分配去向。")
            continue
        member("members", kind, ("rows", "columns"))
        ds = row.get("dataset")
        member("members", ds, p["available_tables"])
        fields = p["available_tables"][ds][1]
        expect(isinstance(row.get("match"), dict), "members", f"{role} 缺少关联字段。")
        for field, value in row["match"].items():
            member("members", field, fields)
            expect(text(value), "members", "需使用实际的分组键 K.字段。")
            member("members", value.removeprefix("K."), p["key_fields"])
        if "text_share" in row:
            member("members", row["text_share"], fields)
        expect(
            isinstance(row.get("pairs"), list) and (row["pairs"] or "text_share" in row),
            "members",
            f"{role} 缺少姓名或份额来源。",
        )
        for pair in row["pairs"]:
            expect(isinstance(pair, dict) and "name" in pair, "members", f"{role} 缺少姓名字段。")
            for key in ("name", "id", "share"):
                if key in pair:
                    member("members", pair[key], fields)


def check_category(node, a, p):
    if node == "supplemental_rates":
        if not a["assignments"]:
            expect(a.get("classification_only") is True, "assignments", "没有补充费率时须明确仅复核原表分类。")
            return
        expect(not a.get("classification_only"), "assignments", "不能既补费率又指定只修订分类。")
        match_keys("assignments", a["assignments"], p["slots"])
        for key, row in a["assignments"].items():
            expect(isinstance(row, dict) and set(row)=={"rate_id", "why"} and text(row.get("why")),
                   "assignments", f"{key} 只允许答复中的费率编号和适用理由。")
            member("assignments", row["rate_id"], p["rates"])
    if node == "line_axes":
        if "choice_labels" in p:
            match_keys("categories", a["categories"], p["choice_labels"])
        else:
            expect(a["categories"] and text(a.get("proof")), "categories", "只修订有依据的分类。")
            for code in a["categories"]:
                member("categories", code, p["labels"])
        for value in a["categories"].values():
            formula("categories", value)
    elif node == "role_dimensions":
        expect(names(a["dimensions"]), "dimensions", "维度代号需要唯一。")
        for code in a["dimensions"]:
            member("dimensions", code, p["dimensions"])
    elif node == "axis_meaning":
        member("field", a["field"], p["fields"])
        labels = [c for pair in p["headers"] for c in pair]
        for key in ("true", "false"):
            member(key, a[key], labels)
        expect(a["true"] != a["false"], "false", "两个相反的条件不能对应同一个列名。")
    elif node == "axis_counterexample":
        member("field", a["field"], p["fields"])
        match_keys("columns", a["columns"], p["required_columns"])
        expect(all(type(v) is bool for v in a["columns"].values()), "columns", "原表各列必须使用布尔值。")


def check_probes(a):
    checks = a.get("checks", [])
    expect(isinstance(checks, list) and len(checks) <= 16, "checks", "每次最多核实 16 个数据疑点。")
    for item in checks:
        expect(isinstance(item, dict) and text(item.get("reason")) and
               not set(item) - {"table", "group", "values", "blank", "nonzero", "equals", "reason"},
               "checks", "请说明何种数据组合需要确认，并使用支持的筛选条件。")
        member("checks", item.get("table"), a["tables"])
        table = a["tables"][item["table"]]
        equals = item.get("equals", {})
        expect(isinstance(equals, dict), "checks", "相等筛选需要字段和值的映射。")
        for field, value in equals.items():
            for part in table.get("parts", [table]):
                member("checks", field, part["fields"])
            expect(text(value) or type(value) in (int, bool), "checks", "筛选值须为非空文字、整数或布尔值。")
        for key in ("group", "values", "blank", "nonzero"):
            keys = item.get(key, [])
            expect(names(keys) and (keys or key in ("blank", "nonzero")), "checks",
                   f"{key} 必须是字段名数组，分组和待查字段不能为空。")
            if key == "group" and keys == ["$row"]:
                continue
            for part in table.get("parts", [table]):
                for field in keys:
                    member("checks", field, part["fields"])
                    if key == "nonzero":
                        expect(part["fields"][field][1] in ("number", "ratio", "money"), "checks",
                               "非零筛选只能引用数值列。")
        expect(not set(item.get("blank", [])) & set(item.get("nonzero", []) + item["values"] + item["group"]),
               "checks", "空白筛选和待核对的字段冲突。")
        expect(not set(item["group"]) & set(item["values"]), "checks", "分组键不能包含待检查的字段。")
        expect(not equals.keys() & set(item.get("blank", []) + item["values"]), "checks",
               "相等筛选不能用于空白列或待核对的字段。")


def check_sources(node, a, p):
    if node in ("bind", "coverage", "bind_fix"):
        check_binding(a, p)
        if node == "bind":
            check_probes(a)
        else:
            expect(not a.get("checks"), "checks", "追加疑点需要重新核查取数依据。")
    elif node == "choose_sources":
        expect(names(a["primary"]) and a["primary"], "primary", "需要无重复的主表编号列表。")
        for code in a["primary"]:
            member("primary", code, p["input"])
        for field in (*SCHEMAS[node], "history"):
            if field not in ("primary", "evidence") and a.get(field) is not None:
                member(field, a[field], p["input"])
    elif node == "line_keys":
        check_line_keys(a, p)
    elif node == "line_inputs":
        cols = p["initial_bindings"][p["main"]][0]["columns"]
        for name, desc in a["fields"].items():
            expect(
                isinstance(desc, list) and len(desc) == 2 and text(desc[0]),
                "fields",
                f"{name} 需要显示名和原列别名。",
            )
            member("fields", desc[1], cols)
        expect(not (a["fields"].keys() & a["metrics"].keys()), "metrics", "主表取数代号与查询指标重复。")
        verify_dependencies(a["metrics"], a["fields"])
    elif node == "lookup_columns":
        match_keys("links", a["links"], p["indicators"])
        for k, links in a["links"].items():
            expect(isinstance(links, dict), "links", "每项需逐字段对应。")
            for key, target in links.items():
                member("links", key, p["indicators"][k]["columns"])
                member("links", target, p["targets"])
        reverse = a.get("reverse", {})
        match_keys("reverse", reverse, p["date_differences"])
        expect(all(type(v) is bool for v in reverse.values()), "reverse", "日期方向需为布尔值。")
    elif node == "bind_rates":
        faults = []
        for key in sorted(a["map"].keys() | p.keys()):
            i = a["map"].get(key)
            if key not in p or type(i) is not int or i not in [c["id"] for c in p[key]["columns"]]:
                faults.append(dict(field="map", key=key, kind="column" if key in p else "unknown",
                                   reason=f"{key} 须使用原始费率列编号。" if key in p else f"{key} 不是待核对项。"))
        if faults:
            raise FieldErrors(faults)
    elif node == "align_choice":
        expect(names(a["choices"]) and a["choices"], "choices", "缺少组合编号或编号重复。")
        for k in a["choices"]:
            member("choices", k, p["groups"])
    elif node in ("align_tables", "align_only_candidates"):
        opts = (
            p.get("options") if node == "align_only_candidates" else [v["columns"] for v in p["candidates"]]
        )
        for cfg in a["align"].values():
            expect(
                isinstance(cfg, dict)
                and isinstance(cfg.get("original"), list)
                and len(cfg["original"]) == len(opts),
                "align",
                "各原表须逐一指定字段。",
            )
            member("align", cfg.get("kind"), sorted(COL_TYPES))
            for cols, item in zip(opts, cfg["original"]):
                member("align", item, cols)


def check_outputs(node, a, p):
    if node in ("layout", "check_layout", "layout_refs"):
        field = "columns" if node == "layout" else "mapping"
        for title, ref in a[field].items():
            expect(
                text(title) and text(ref) and ref.startswith(("M.", "K.")),
                field,
                f"列 {title} 需要 M.指标或 K.键。",
            )
        if node == "layout":
            expect(names(a["sheets"]) and a["sheets"], "sheets", "需列出工作表名称。")
            expect(not a["metrics"].keys() & p["metrics"].keys(), "metrics", "不能替换原有指标。")
    elif node == "endpoints":
        member("end", a["end"].removeprefix("M."), {**p["columns"], **a["metrics"]})
    elif node == "subtotal_types":
        match_keys("balances", a["balances"], p["candidates"])
        expect(all(type(v) is bool for v in a["balances"].values()), "balances", "每项需为布尔值。")
    elif node == "role_rates":
        expect(
            a["rates"]
            and all(text(k) and (text(v) or type(v) in (float, int)) for k, v in a["rates"].items()),
            "rates",
            "角色需要名称与比例表达式。",
        )
    elif node == "role_cells":
        check_roles(a, p)
    elif node == "allocation":
        check_people(a, p)
    elif node == "exception_scope":
        expect(names(a["outputs"]) and a["outputs"], "outputs", "须指明本次例外对应的输出。")
        for code in a["outputs"]:
            member("outputs", code, p["outputs"])
    elif node == "unlisted_combination":
        formula("predicate", a["predicate"])
        if a["predicate"] != "False":
            member("quote", a.get("quote"), [x["answer"] for x in p["evidence"]])
    elif node == "line_dimensions":
        check_dimensions(a, p)


def validate(node, answer, packet):
    """Reject malformed fields. A legitimate objection is never a failed formatting test."""
    a = answer
    expect(node in SCHEMAS, "", f"未登记输出规范的步骤 {node}。")
    expect(isinstance(a, dict) and a, "", "需要非空 JSON 对象。")
    if node in OPTIONAL and "other" in a:
        expect(type(a["other"]) is bool, "other", "是否无适用项必须以布尔值表示。")
    if node in OPTIONAL and a.get("other") is True:
        expect(not (a.keys() & SCHEMAS[node].keys()), "", "无适用项与已选择分类不能同时出现。")
        return
    if node == "compute_metrics" and a.get("missing"):
        expect(text(a["missing"]), "missing", "请说明缺少的字段和原因。")
        return
    if node == "revise" and a.get("binding_error"):
        expect(text(a["binding_error"]), "binding_error", "请说明需要修订的字段和来源。")
        return
    if node == "physical_classification":
        from .calculation_bands import check_classification
        return check_classification(a, packet)
    if node == "line_rate":
        return check_rate(a, packet)
    problems = []
    for key, kind in SCHEMAS[node].items():
        try:
            need(a, {key: kind})
        except InvalidReply as issue:
            problems.append(issue)
    if len(problems) > 1 and not node.startswith(REVIEW + ("adjudicate_",)):
        raise FieldErrors([dict(field=e.field, reason=str(e), kind="shape") for e in problems])
    if problems:
        raise problems[0]
    if node == "project_contract" and "objections" in a:
        items = a["objections"]
        expect(type(items) is list and all(text(v) for v in items),
               "objections", "请把各项异议分别列为非空文字。")
        expect(not a["supported"] or not items, "objections", "仍有审核异议，不能判定通过。")
    if node == "agent_plan":
        from .calculation_director import validate_plan
        return validate_plan(a, packet)
    if node == "semantic_checks":
        from .calculation_semantics import validate_checks
        return validate_checks(a, packet)
    if node == "course_correct":
        from .calculation_director import validate_direction
        return validate_direction(a, packet)
    if node == "evaluate_options":
        from .calculation_decisions import validate_choice
        return validate_choice(a, packet)
    if node == "review_probe":
        from .calculation_challenge import build_claims
        build_claims(a, packet)
        return
    if node == "report_layout":
        expect(set(a) in ({"mode"},{"mode","ref","quote"}) and a["mode"] in {"observed","declared"},
               "mode","只可选择列示实际项或所有已声明类别。")
        if a["mode"]=="declared" or a.get("ref","")!="" or a.get("quote","")!="":
            expect(text(a.get("ref")) and text(a.get("quote")) and a["ref"] in packet["evidence"]
                   and len(a["quote"].strip())>=4
                   and a["quote"] in packet["evidence"][a["ref"]]["text"],
                   "quote","须给出当前原文编号及至少四字连续列示依据。")
        return
    if node.startswith(REVIEW):
        expect(
            a["version"] == packet["version"], "version", "核对的版本与当前计算结果不符，必须重新独立核对。"
        )
        if node.startswith("independent_") and a["verdict"] == "inspect":
            expect(bool(a["issues"]) and all(map(text, a["issues"])), "issues", "请列出需要查原件的具体问题。")
            expect(isinstance(a.get("lookups"), list) and bool(a["lookups"]), "lookups", "需指定待查的已绑定字段。")
            return
        member("verdict", a["verdict"], ("pass", "revise", "question"))
        expect(not a.get("lookups"), "verdict", "还有未执行的原件核对，不能提交最终结论。")
        expect(
            len(a["evidence"]) >= 3 and all(map(text, a["evidence"])), "evidence", "需要三项具体核对依据。"
        )
        expect((a["verdict"] == "pass") == (a["issues"] == []), "issues", "复核结论与问题清单冲突。")
        return
    if node.startswith("adjudicate_"):
        member("action", a["action"], ("保留现有算式", "必须修改算式", "无法核实"))
        if a["action"] == "保留现有算式":
            sources = [str(t) for t in packet["facts"] + packet["schedules"]]
            sources += [str(v) for row in packet["actual_expressions"] for v in row]
            sources += [str(packet[k]) for k in ("roles", "patterns") if k in packet]
            expect(
                len(a["quote"]) >= 4 and any(a["quote"] in s for s in sources),
                "quote",
                "必须有原文或算式逐字引文。",
            )
        return
    if node.startswith("obligation_"):
        patch = a["patch"]
        expect(not set(patch) - {"metrics"}, "patch", "只能修改本次复核的指标。")
        check_metrics(patch, "patch")
        verify_dependencies(patch.get("metrics", {}), packet.get("available", {}), "patch")
    if node in (
        "revise",
        "input_review",
        "missing_inputs",
        "grouped_metrics",
        "columns",
        "join_check",
        "compute_metrics",
    ):
        scope = {
            "input_review": {"metrics", "drop", "where"},
            "missing_inputs": {"metrics", "where"},
            "columns": {"metrics"},
            "join_check": {"metrics"},
            "grouped_metrics": {"metrics", "gross", "net", "holds", "amount"},
            "compute_metrics": EDITABLE - {"drop", "where"},
            "revise": EDITABLE,
        }[node]
        expect(not set(a) - scope - {"notes", "reason"}, "", f"此步骤只允许修订 {sorted(scope)}。")
        if node == "revise":
            expect(set(a) & EDITABLE, "", "未提出实际修订。")
    if "metrics" in SCHEMAS[node] or node == "revise":
        check_metrics(a)
    if node in {"source_metrics", "grouped_inputs", "input_review", "missing_inputs", "compute_metrics",
                "grouped_metrics", "revise", "verify_relations"}:
        check_scope(a, packet)
    if node == "grouped_metrics" and packet.get("free_fields"):
        missing = set(packet["free_fields"]) - a["metrics"].keys()
        expect(not missing, "metrics", f"仍有未处理的明细引用，请核对 {sorted(missing)[:8]}。")
    if node in ("ladders", "revise", "compute_metrics") and "schedules" in a:
        check_steps(a["schedules"])
    if node == "compute_metrics":
        previous = packet["existing"]["metrics"]
        verify_dependencies(a["metrics"], previous)
        all_metrics = {**previous, **a["metrics"]}
        for item in ("amount", "gross", "net"):
            if item in a:
                member(item, a[item].removeprefix("M."), all_metrics)
        for hold in a.get("holds", {}):
            member("holds", hold, all_metrics)
        for code in set(previous).intersection(a["metrics"]):
            expect(previous[code] == a["metrics"][code], "metrics", f"派生公式不能覆盖原始指标 {code}。")
    if node in ("source_metrics", "grouped_inputs"):
        expect(a["metrics"], "metrics", "尚未提供任何有效取数指标。")
        verify_dependencies(a["metrics"], {})
    if node in ("endpoints", "columns", "layout"):
        verify_dependencies(a["metrics"], packet["columns" if node == "endpoints" else "metrics"])
    if node == "join_check":
        match_keys("metrics", a["metrics"], packet)
    if node == "verify_relations":
        for k in a["metrics"]:
            member("metrics", k, packet["sources"])
    if "rounding" in SCHEMAS[node]:
        r = a["rounding"]
        choices = ("per_record", "after_sum", "none") if node == "allocation" else ("each", "after_sum")
        member("rounding", r.get("when"), choices)
        if "digits" in r or r["when"] != "none":
            expect(
                type(r.get("digits")) is int and 0 <= r["digits"] <= 8,
                "rounding",
                "需指定 0 至 8 的整数位数。",
            )
    check_category(node, a, packet)
    check_sources(node, a, packet)
    check_outputs(node, a, packet)
