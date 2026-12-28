"""Resolve role rates by referencing table cells for observed categorical combinations."""

from __future__ import annotations

import json
import re
from copy import deepcopy
from decimal import Decimal

from .calculation_evidence import tables
from .calculation_obligations import source_lines
from .calculation_run import NeedEvidence, require_answer


def table_owners(matrices):
    """Only literal, unambiguous business-unit headings can bind a table."""
    result = {}
    for ident, grid in matrices.items():
        names = {
            m[1]
            for t in grid.get("headings", [])
            for m in re.finditer(r"([A-Za-z\u4e00-\u9fff0-9]+)\s*事[业業]部", re.sub(r"^第\d+页\s*", "", t))
        }
        if len(names) == 1:
            result[ident] = names.pop()
    return result


def dimension_contract(dimensions, matrices, selected):
    selected = list(dict.fromkeys(selected))
    owners = table_owners(matrices)
    if len(set(owners.values())) > 1:
        candidates = []
        for k, (_, _, values) in dimensions.items():
            if not values or not all(isinstance(x, str) for x in values):
                continue
            matches = [[name for name in set(owners.values()) if v.startswith(name)] for v in values]
            if all(len(items) == 1 for items in matches):
                candidates.append(k)
        if candidates and not set(candidates).intersection(selected):
            selected.append(candidates[0])
    # A date comparison used as the table's two-way classifier must be
    # represented even if an LLM chose only the business unit.
    for k, (title, formula, values) in dimensions.items():
        if not values or not all(type(v) is bool for v in values):
            continue
        if any(
            title.removeprefix("是否") == name.rstrip("*＊") for g in matrices.values() for name in g["columns"]
        ):
            if k not in selected:
                selected.append(k)
    return selected


def check_owner(grid_id, values, matrices):
    owners = table_owners(matrices)
    matched = {
        k
        for k, text in owners.items()
        if any(isinstance(v, str) and v.startswith(text) for v in values.values())
    }
    if matched and grid_id not in matched:
        raise NeedEvidence(f"标题与实际部门不符，{values} 对应 {sorted(matched)}，所选为 {grid_id}。")


def resolve_option(cell, values, opt, groups):
    # A paired positive and negative label in one cell is a distinct axis.
    tags = re.findall(r"\d+(?:\.\d+)?\s*[%％]?\s*(非?[\u4e00-\u9fff]+)", cell)
    if len(tags) != 2 or not any(x == "非" + y for x, y in (tags, tags[::-1])):
        return opt
    term = next(x for x in tags if not x.startswith("非"))
    bare = term.rstrip("區区")
    if len(bare) < 2:
        return opt
    # Resolve a paired label only when the positive class actually exists
    # in a single populated dimension. Unknown applicability remains blocked.
    fields = {
        k
        for g in groups.values()
        for k, v in g.items()
        if isinstance(v, str) and bare in v and "非" + bare not in v
    }
    if len(fields) != 1:
        return opt
    value = values[next(iter(fields))]
    if not isinstance(value, str) or not value.strip():
        raise NeedEvidence(f"需核对 {term} 的实际分类。")
    tag = term if bare in value and "非" + bare not in value else "非" + term
    return tags.index(tag) + 1


def lock_columns(groups, matrices, mapping, axis):
    """Apply verified heading bindings, regardless of ordering or truthiness."""
    out = deepcopy(mapping)
    for group, values in groups.items():
        row = out["map"][group]
        check_owner(row["table"], values, matrices)
        labels = matrices[row["table"]]["columns"]
        if len(labels) == 1:
            row["column"] = 1
            continue
        if not axis:
            continue
        value = values[axis["field"]]
        label = axis["true"] if value is True else axis["false"] if value is False else None
        if not label or labels.count(label) != 1:
            raise NeedEvidence("所选制度表缺少已核实的分类列，或同名列无法唯一定位。")
        row["column"] = labels.index(label) + 1
    return out


async def verify_axis(model, inv, dimensions, groups, matrices, roles, save):
    fields = {k: v for k, v in dimensions.items() if all(type(g[k]) is bool for g in groups.values())}
    headers = [
        m["columns"] for m in matrices.values() if len(m["rows"]) >= len(roles) and len(m["columns"]) == 2
    ]
    if not fields or not headers:
        return None
    from .calculation_attestation import relevant

    terms = str(headers) + " " + str(fields)
    payload = dict(
        fields=fields, headers=headers, scope=inv["scope"], rules=relevant(terms, source_lines(inv), 12)
    )
    spec = """独立判断原表的两个列名与布尔字段实际逻辑的关系。忽略表格顺序。先将实际表达式代入成立和不成立的例子，例如比较号 > 成立时一定是严格大于，等于阈值时一定不成立。根据制度逐字选择完整列名（含星号）。返回 {"reason":"描述比较结果与制度定义","field":"字段代号","true":"条件成立时的原表列名","false":"条件不成立时的原表列名"}。没有匹配关系则返回 {"other":true}。"""
    direct = require_answer(await model.request("axis_meaning", spec, payload, review=True, maximum=1300))
    other = dict(payload, headers=[list(reversed(h)) for h in headers])
    labels = list(dict.fromkeys(col for cols in other["headers"] for col in cols))
    other["required_columns"] = labels
    reverse_prompt = """只验证分类边界。从中文制度解释原表的每列条件，在严格不等式的等号处代入判定。required_columns 中每个原列名（含星号）都必须在 columns 作为键出现一次，分别对应 JSON 布尔值，不得遗漏 false。只返回 {"proof":"两个相反的具体代入例子及各自选取列","field":"唯一适用的字段代号","columns":{"完整原列名一":true,"完整原列名二":false}}。示例值不决定真实顺序，请根据表达式独立判断。如果没有适用分类则返回 {"other":true}。"""
    for attempt in range(3):
        reverse = require_answer(
            await model.request(
                "axis_counterexample",
                reverse_prompt,
                other,
                review=True,
                maximum=1300,
            )
        )
        if reverse.get("other"):
            break
        cols = reverse.get("columns")
        if isinstance(cols, dict) and set(cols) == set(labels) and all(type(v) is bool for v in cols.values()):
            break
        save("axis-incomplete-" + str(attempt), reverse)
        other["error"] = "只修复漏列或类型错误。需逐列输出所有列名和布尔值。"
    if (direct.get("other") is True) != (reverse.get("other") is True):
        # Abstention differs from a contrary mapping. Recheck the abstaining
        # direction once with original sources, keeping the other verdict blind.
        from .calculation_conditions import review_contrasts
        forward = direct.get("other") is True
        node, prompt, inputs = (("axis_meaning", spec, payload) if forward
                                else ("axis_counterexample", reverse_prompt, other))
        sources = [{k: m.get(k) for k in ("file", "page", "headings", "columns")}
                   for m in matrices.values() if m["columns"] in headers]
        exprs = {k: v for k, v in fields.items() if len(v) > 1 and isinstance(v[1], str)}
        examples = review_contrasts({"metrics": exprs}, inv["scope"].get("period"), computed=True)
        retry = dict(inputs, original_tables=sources, comparison_examples=examples)
        save("axis-abstention", dict(meaning=direct, counterexample=reverse, retry=node, examples=examples))
        prompt += (" 上次没有找到对应关系。仅核对 original_tables 的实际列名和 fields 中的表达式，"
                   "不要把其他表中的近似列名并入。comparison_examples 是左侧表达式结果的假设值及比较结果，"
                   "不能替代制度。不能确定对应关系仍返回 other，存在制度冲突返回 question。")
        if forward:
            direct = require_answer(
                await model.request("axis_meaning", prompt, retry, review=True, maximum=1800)
            )
        else:
            reverse = require_answer(
                await model.request("axis_counterexample", prompt, retry, review=True, maximum=1800)
            )
    save("axis-evidence", dict(meaning=direct, counterexample=reverse))
    if direct.get("other") and reverse.get("other"):
        return None
    if (
        direct.get("field") not in fields
        or direct["field"] != reverse.get("field")
        or not direct.get("true")
        or not direct.get("false")
        or not direct.get("reason")
        or not reverse.get("proof")
        or not isinstance(reverse.get("columns"), dict)
        or set(reverse["columns"]) != set(labels)
        or reverse.get("columns", {}).get(direct["true"]) is not True
        or reverse.get("columns", {}).get(direct["false"]) is not False
    ):
        raise NeedEvidence(
            f"分类与原表列名的正反验证不一致。原列名为{labels}。"
            f"按表达式选列得到{direct}，从原表反查得到{reverse}。请核对条件和两列的含义。"
        )
    return direct


def cells(inv):
    groups = {}
    for f, p, g in tables(inv):
        if len(g) < 2 or len(g[0]) < 2 or not all(row[0] for row in g[1:]):
            continue
        vals = []
        for row in g[1:]:
            if not all(re.match(r"^[0-9]", x.strip()) for x in row[1:]):
                break
            if all("%" in x for x in row[1:]) and any(ch.isdigit() for ch in row[0]):
                break
            vals.append(row)
        if len(vals) == len(g) - 1:
            context = [
                line
                for line in inv["documents"][f].splitlines()
                if line.startswith(f"第{p}页 ") and "|" not in line
            ]
            groups[f"S{len(groups) + 1}"] = dict(file=f, page=p, headings=context, columns=g[0][1:], rows=vals)
    return groups


def share_in_cell(cell, unit, option):
    matches = list(re.finditer(r"(\d+(?:\.\d+)?)\s*([%％]?)", cell))
    if type(option) != int or not 1 <= option <= len(matches):
        raise NeedEvidence("制度比例列的选项不存在。")
    if len(matches) == 1 and not re.fullmatch(r"\s*\d+(?:\.\d+)?\s*[%％]?\s*", cell):
        raise NeedEvidence("制度单元格混合了文字条件，请先明确实际适用值。")
    selected = matches[option - 1]
    if unit not in ("percent", "raw"):
        raise NeedEvidence("请指定制度比例单位。")
    val = Decimal(selected[1]) / (100 if selected[2] or unit == "percent" else 1)
    if val < 0 or val > 1:
        raise NeedEvidence("角色比例超出范围。")
    return val


def assembled(groups, answer, matrices, roles):
    rates = {k: "0" for k in roles}
    audit = []
    if set(answer["map"]) != set(groups):
        raise NeedEvidence("分配费率表未覆盖本批所有实际分类。")
    for g, conditions in reversed(list(groups.items())):
        entry = answer["map"][g]
        sid = entry["table"]
        cfg = answer["tables"][sid]
        grid = matrices[sid]
        col = entry["column"]
        if type(col) != int or not 1 <= col <= len(grid["columns"]):
            raise NeedEvidence("制度列号超出范围。")
        if set(cfg["roles"]) != set(roles) or len(set(cfg["roles"].values())) != len(roles):
            raise NeedEvidence("制度角色与分配名单没有一一对应。")
        if set(entry.get("options", {})) - set(roles):
            raise NeedEvidence("多值单元格使用了未知角色。")
        total = Decimal(0)
        condition = " and ".join(f"M.{k} == {v!r}" for k, v in conditions.items()) or "True"
        for name, num in cfg["roles"].items():
            if type(num) != int or not 1 <= num <= len(grid["rows"]):
                raise NeedEvidence("角色行号超出范围。")
            row = grid["rows"][num - 1]
            val = row[col]
            opt = entry.get("options", {}).get(name)
            if opt is None and len(re.findall(r"\d+(?:\.\d+)?", val)) == 1:
                opt = 1
            opt = resolve_option(val, conditions, opt, groups)
            rate = share_in_cell(val, cfg["unit"], opt)
            audit.append(
                dict(
                    group=g,
                    condition=conditions,
                    role=name,
                    file=grid["file"],
                    page=grid["page"],
                    row=num + 1,
                    column=col + 1,
                    observed=val,
                    source_role=row[0],
                    source_label=grid["columns"][col - 1],
                    option=opt,
                    rate=str(rate),
                )
            )
            rates[name] = f"iff({condition}, {rate}, {rates[name]})"
            total += rate
        if total != 1:
            raise NeedEvidence(f"{g} 在原件中的制度比例合计为 {total}。")
    return rates, audit


async def resolve(model, inv, rates, d, objects, roles, save):
    matrices = {k: v for k, v in cells(inv).items() if len(v["rows"]) >= len(roles)}
    if any(table_owners(matrices)):
        matrices = {k: matrices[k] for k in table_owners(matrices)}
    if not matrices:
        return None
    dimensions = {
        k: (label, d["metrics"][k][1], choices) for k, (label, choices) in rates["dimensions"].items()
    }
    task = dict(source=matrices, dimensions=dimensions, roles=list(roles), evidence=rates["evidence"])
    answer = require_answer(
        await model.request(
            "role_dimensions",
            """按本批材料找到决定制度角色比例的维度，通常只有少数几个类别字段或布尔指标。只选维度，不写任何比例或算式。请根据角色表标题、分类和真实字段及其表达式返回 {"dimensions":["实际指标代号"],"why":"判定依据"}，请使用维度字典的英文键，并保证全部费率分类可辨认。若无对应角色矩阵则返回 {"other":true}。""",
            task,
            review=True,
            maximum=1200,
        )
    )
    if answer.get("other") and not table_owners(matrices):
        return None
    chosen = dimension_contract(dimensions, matrices, answer.get("dimensions", []))
    save("role-dimensions", dict(proposed=answer, checked=chosen, owners=table_owners(matrices)))
    if any(i not in dimensions for i in chosen):
        raise NeedEvidence("选择费率维度时必须使用已绑定指标。")
    observed = {}
    for r in objects:
        key = {k: r["metrics"][d["metrics"][k][0]] for k in chosen}
        observed[json.dumps(key, sort_keys=True)] = key
    if len(observed) > 50:
        raise NeedEvidence("实际费率分类过多，请复核选取的维度。")
    groups = {f"G{i}": v for i, v in enumerate(observed.values(), 1)}
    task.update(groups=groups, selected=chosen, owners=table_owners(matrices))
    task["dimensions"] = {k: dimensions[k] for k in chosen}
    axis = await verify_axis(model, inv, task["dimensions"], groups, matrices, roles, save)
    if (
        axis is None
        and any(len(m["columns"]) == 2 for m in matrices.values())
        and any(all(type(g[k]) is bool for g in groups.values()) for k in chosen)
    ):
        raise NeedEvidence("原表的两列与新旧分类尚未对应。")
    spec = """只做制度表的物理位置选择。根据 source 标题和部门逐个判断 groups 应用哪张表。不要自行计算或抄写费率。
    表ID用S开头，组ID用G开头。每张表roles是全部角色中文名到rows中一基行号（不含标题行）的映射。options仅在单格有两种或多种比例时填写，按文字从左至右的数字顺序，从1开始编选项序号。每个多值单元格都必须独立选，不漏组。不把比例数字当成序号。unit按原文，制度裸值以百分数为单位时选percent。"""
    if axis:
        task["fixed_axis"] = axis
        task["groups"] = {
            i: {k: (axis["true"] if v else axis["false"]) if k == axis["field"] else v for k, v in g.items()}
            for i, g in groups.items()
        }
        spec += " 列名已按制度核定，groups 内已是精确列名，省略 column。只选表、行和格内选项。"
    else:
        spec += " 逐组填写 column，为 columns 中从 1 开始的下标（不含角色名列）。布尔值 True 表示表达式成立。"
    selection = {"table": "表ID"}
    if not axis:
        selection["column"] = 1
    selection["options"] = {"同格多值的角色名": 1}
    spec += " 返回如下结构，序号为示例：" + json.dumps(
        dict(tables={"表ID": dict(unit="percent或raw", roles={"角色名": 1})},
             map={"组ID": selection}, proof="逐类选择依据"), ensure_ascii=False)
    for i in range(3):
        mapping = require_answer(await model.request("role_cells", spec, task, review=True, maximum=4600))
        save(f"role-matrix-{i}", dict(groups=groups, selection=mapping))
        try:
            locked = lock_columns(groups, matrices, mapping, axis)
            resolved, evidence = assembled(groups, locked, matrices, roles)
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            save(f"role-problem-{i}", str(exc)[:280])
            task.update(previous=mapping, error=str(exc)[:280])
            continue
        save("bound-matrix", locked)
        save("physical-rates", evidence)
        return resolved
    raise NeedEvidence("制度表分类未能完整映射。")
