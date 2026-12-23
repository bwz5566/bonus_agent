"""Require evidence of exceptions and rounding, rather than an unsubstantiated PASS."""

import re

from .calculation_author import _RULES, merge
from .calculation_evidence import alias_evidence, bind_schedules, summarize
from .calculation_run import NeedEvidence, require_answer


def source_lines(inv):
    for name, text in inv["documents"].items():
        for line in text.splitlines():
            if line.strip():
                yield line.strip()
    for t in inv["sheets"].values():
        for row in t.get("rows", []):
            yield " | ".join(row)


def evidence(inv):
    lines = list(source_lines(inv))
    return {
        "classification": [
            x
            for x in lines
            if re.search(
                r"当.+(归类|指定|不等于)|归类为|系数表|特殊分类|维度处理|阶梯提成率和|指定等级|分级|额外规则|负毛利|负数天数|使用.{0,18}的比例",
                x,
            )
        ],
        "funding": [
            x
            for x in lines
            if re.search(
                r"舍入|项目.+保留到|先.+保留.{0,6}位|四舍五入|计算列|应发提成|最终提成比例|未舍入|奖金包和|单行奖金|基础金额",
                x,
            )
        ],
        "fallback": [
            x for x in lines if re.search(r"查不到|缺失|无对应|空白|为\s*0.{0,15}系数|系数指定|无预算", x)
        ],
    }


async def grounded(model, inv, b, draft, plan, objects, originals, save):
    d, proof = await bind_schedules(model, inv, draft)
    save("pointed", proof)
    alias = alias_evidence(inv, b, plan, objects, originals)
    save("case_candidates", alias)
    ev = evidence(inv)
    if alias:
        task = {}
        for item in alias:
            if not item.get("unique"):
                raise NeedEvidence("同一关联键存在不同大小写原值，需先确认身份。")
            alias_id = next(k for k, m in d["metrics"].items() if m[0] == item["metric"])
            task[alias_id] = {"original": d["metrics"][alias_id], "unmatched": item}
        reply = require_answer(
            await model.request(
                "join_check",
                _RULES
                + """
        这是对未匹配参考值的独立核查。observed为实际对象，alternatives为仅大小写不同的候选，support是原材料中候选写法和实际对象共用的编号、列名和行号。确认有充分证据属于同一实体时，只对同一查找键使用显式大小写折叠，保留编号精确匹配及所有其他月份或筛选条件。证据不足或可能混淆身份请提问。返回 {"metrics":{"原代号":["原中文名","修正后完整算式","证据"]}}。修改 q 查询：从 match 中移除且仅移除待折叠的字段，在 where 中补充 casefold(F.表内字段)==casefold(K.键名)，如原本用M.指标则按M.指标。原where条件须合并保留，空值需保护；所有其他字段不变，保留duplicates、empty和nulls选项。禁止特定名称替换。""",
                task,
                review=True,
                maximum=3400,
            )
        )
        if set(reply.get("metrics", {})) != set(task):
            raise NeedEvidence("未匹配对象没有全部核查。")
        d = merge(d, reply)
        save("join_decision", reply)
    for stage, lines in ev.items():
        if not lines:
            continue
        names = {k: v[0] for k, v in d["metrics"].items()}
        selected = {k: v[1] for k, v in d["metrics"].items() if "q(" not in v[1]}
        task = dict(
            scope=inv["scope"],
            key_fields=b["keys"],
            available=names,
            formulas=selected,
            funds={k: d[k] for k in ("gross", "amount", "holds", "net") if k in d},
            observed_values=summarize(d, objects),
            clauses=lines[:22],
        )
        if stage == "classification":
            task["brackets"] = list(d.get("schedules", {}))
            task["source_tables"] = [
                x for x in source_lines(inv) if "|" in x and re.search(r"系数|毛利率|^\|\s*\d+.*%.*\d+\.\d", x)
            ][:45]
            focus = """对照 clauses 每一个派生分类条件：如果原始区域或类别需要按另一个字段条件派生一个新类别，而公式只比较原表分类名称，就是缺失逻辑，不能认为出现了类别字符串即已执行。表内直接不存在的类别必须明确可达，列出触发该类的条件。请在metrics增加派生指标并应用于所有适用的费率和系数计算。不能改动非适用维度。逐项检查各分类系数表。各档位名称见brackets，tier('表名',M.基数)为累进金额。"""
        elif stage == "funding":
            focus = """逐个核对要求的金额列、项目层认定及舍入。digits只对总和取整，不能代替单笔舍入。若原文要求单个项目或单行取分，且amount与net指向同一未舍入指标或缺少round，必须返回独立新指标如 [["分配金额","round(M.原余额,2)","条款"]]（实际为一层数组），并用同级amount指向新指标代号，原net保留原精度。输出必需的比率和扣款前后中间金额如缺少也应新增。不要编制人员公式或修改制度。"""
        else:
            focus = """检查每个默认条件触发后，最终使用的系数是否仍符合原文。比率临时取1再套档可能导致最终系数并非1，必须在系数上显式保证。没有依据的比例不能伪造为100%。不增加无根据的其他规则。"""
        prompt = (
            _RULES
            + focus
            + """
        这是独立的公式审查。必须逐条用算式证明适用规则已落实。只返回 {"checked":"具体引用代号、实际生效路径、未覆盖的条件","patch":{"metrics":{"代号":["列名","算式文本","依据"]}}}。必须修复全部已确认缺口，不能只提意见。只改当前主题。无需修改的patch={}。只给新增及需替换的指标。用 == 做相等比较。新增指标的中文显示名必须唯一，避免与现有列名重复。不得返回名单比例、任何参考金额。"""
        )
        reply = require_answer(
            await model.request("obligation_" + stage, prompt, task, review=True, maximum=5100)
        )
        save("obligation_" + stage, reply)
        if not reply.get("checked") or not isinstance(reply.get("patch"), dict):
            raise NeedEvidence("逐条审查未返回具体核对结果。")
        d = merge(d, reply["patch"])
    return d


def check_references(draft, binding, rows, inv):
    import ast
    import copy
    import unicodedata

    d = copy.deepcopy(draft)
    source = "\n".join(source_lines(inv))
    changed = []
    keys = set(binding["keys"])
    metrics = set(d["metrics"])
    for mid, parts in d["metrics"].items():
        original = parts[1]
        tree = ast.parse(original.strip(), mode="eval")
        notes = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                if node.value.id == "M" and node.attr not in metrics and node.attr in keys:
                    node.value.id = "K"
                    notes.append("唯一原表分组键 " + node.attr)
                if node.value.id == "K" and node.attr not in keys and node.attr in metrics:
                    node.value.id = "M"
                    notes.append("唯一已绑定指标 " + node.attr)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Compare)
                and len(node.ops) == 1
                and isinstance(node.ops[0], (ast.Eq, ast.NotEq))
            ):
                # A spelling alternative is usable only if the exact token occurs
                # in cited rule text AND in this key's domain. Never merge identities.
                left, right = node.left, node.comparators[0]
                if not (
                    isinstance(left, ast.Attribute)
                    and isinstance(left.value, ast.Name)
                    and left.value.id == "K"
                    and isinstance(right, ast.Constant)
                    and isinstance(right.value, str)
                ):
                    continue
                domain = {r["key_values"].get(left.attr) for r in rows}
                norm = lambda x: unicodedata.normalize("NFKC", x)
                values = {x for x in domain if isinstance(x, str) and norm(x) == norm(right.value)}
                if right.value not in domain and len(values) == 1 and next(iter(values)) in source:
                    notes.append(f"原件及数据一致的文字常量 {right.value!r} -> {next(iter(values))!r}")
                    right.value = next(iter(values))
        if notes:
            parts[1] = ast.unparse(tree)
            changed.append([mid, original, parts[1], notes])
    return d, changed


async def check_outputs(model, inv, b, d, rows, save):
    from .calculation_evidence import tables

    d, edits = check_references(d, b, rows, inv)
    save("references", edits)
    task = dict(
        scope=inv["scope"],
        columns={k: v[0] for k, v in d["metrics"].items()},
        expressions={k: v[1] for k, v in d["metrics"].items() if "q(" not in v[1]},
        keys=b["keys"],
        funding={k: d[k] for k in ("amount", "net", "gross", "holds", "digits") if k in d},
        sheets=[
            dict(page=p, rows=grid)
            for _, p, grid in tables(inv)
            if not any("%" in str(c) for row in grid[1:] for c in row[1:])
        ],
        clauses=evidence(inv)["funding"],
    )
    answer = require_answer(
        await model.request(
            "endpoints",
            _RULES
            + """
    你是计算终点及分档完备性的检查员。返回 {"end":"最终用于分配的指标代号","proof":"说明金额从哪里流到哪里及制度表每一列档数","metrics":{要替换或新增的代号:["唯一列名","算式文本","实际依据"]}}。必须逐一核对每一列分档表区间数量和对应分支，若原表五档只有四个返回值，找出遗漏档。重点检查不同分类各自使用的系数，保留原公式的条件及层级。未命中预算的系数须遵守原文。金额按单个对象先舍入时，end必须选用相应的已舍入指标代号而非未舍入值，digits只管汇总。核对原文输出列是否缺少中间小计及比率，补全缺失项。不要改取数、分类身份和已正确阶梯参数。仅修改必要字段。""",
            task,
            review=True,
            maximum=5200,
        )
    )
    save("endpoint", answer)
    d = merge(d, {"metrics": answer.get("metrics", {})})
    end = answer["end"].removeprefix("M.")
    if end not in d["metrics"]:
        raise NeedEvidence("未绑定金额终点。")
    d["amount"] = end
    return d
