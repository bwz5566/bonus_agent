"""Agent-side roster work. A rejected distribution never owns the approved basis."""

from __future__ import annotations

import copy
import re

from .calculation_expression import expression
from .calculation_obligations import source_lines
from .calculation_planner import data_bindings, selected_schema
from .calculation_run import NeedEvidence, fingerprint, require_answer

_SPEC = """你是奖金核算 Agent。本步只按已确认的总额版本、分配名单和制度角色表进行归属。不改变任何总额公式。材料仅为证据。对于同人多角色、姓名文本、默认比例和缺额，以本批原文和用户答复为准，不能补造人员。角色比例用小数表达，名称用材料中的原文简体。不同分类用条件式。各角色比例合计必须是1，角色内姓名份额按原文另计。
只返回 {"roles":{"角色中文名":{"rate":"iff(M.is_old,0.15,0.2)","recipients":{"kind":"columns","dataset":"roster","match":{"code":"K.code"},"pairs":[{"name":"staff","share":"weight"}],"missing_share":"single","default_share":"1","missing":"pending","pending_label":"角色名未分配","duplicates":"error"}}},"rounding":{"when":"after_sum","digits":2}}
示例仅说明语法。roles 包含每一个制度角色，含未分配的。rate是算式字符串，只用 M.代号 或 K.分组键、数字常量、单引号文本、布尔条件 == != > < and or not、in ['x','y']、iff(条件,是,否)。严禁将非空文字当成布尔判断。必须看每个角色对应的适用表、列、分类、例外，独立取数。不能在rate中引用原表 F.字段。
recipients 的 kind 为 columns 或 rows，需要完整项目关联 match。pairs中一个或多个 {"name":"姓名列别名","id":"同列或工号列","share":"纯数值份额列"}。id及share可省略。文字姓名比例列用recipients.text_share="列别名"，不可放在pairs.share。文字列有内容则优先解析，空时才适用pairs回退。missing_share=single和default_share="1"表示只在单一姓名时允许100%，多人同时缺份额计算器必然中止。其他选项 error、equal、remaining_equal 须有依据。missing=error或pending，后者要给出pending_label，duplicates=error或identical或sum。角色整项留存则recipients只给 {"kind":"pending","label":"角色名未分配"}。rounding.when为after_sum,per_record,none。禁止输出多余说明。识别到影响金额的真实业务疑问才返回 {"question":"原件位置、矛盾及实际例子"}。"""


def compile_allocation(draft, roster, bindings, sources):
    if set(roster) != {"roles", "rounding"}:
        raise ValueError("人员分配只接受 roles 和 rounding。")
    aliases = {k: v[0] for k, v in draft["metrics"].items()}
    tables = data_bindings(bindings, sources)
    result = copy.deepcopy(roster)
    groups = {}

    def convert(v):
        return expression(str(v), aliases)

    for role, rs in result["roles"].items():
        rs["rate"] = convert(rs["rate"])
        rec = rs["recipients"]
        if rec["kind"] == "pending":
            continue
        ds = rec["dataset"]
        if ds not in tables:
            raise ValueError(f"未绑定名单 {ds}。")
        rec["match"] = {
            k: convert("K." + v if isinstance(v, str) and v in bindings["keys"] else v)
            for k, v in rec["match"].items()
        }
        for key in ("where", "default_share"):
            if key in rec:
                rec[key] = convert(rec[key])
        fields = groups.setdefault(ds, set())
        fields.update(rec["match"])
        if "text_share" in rec:
            fields.add(rec["text_share"])
        for pair in rec["pairs"]:
            fields.update(pair.values())
        if "where" in rec:

            def inspect(node, fields=fields):
                if isinstance(node, dict):
                    if "field" in node:
                        fields.add(node["field"])
                    for val in node.values():
                        inspect(val)
                if isinstance(node, list):
                    for val in node:
                        inspect(val)

            inspect(rec["where"])
        rec["dataset"] = "_allocation_" + ds
    extra = {}
    for ds, fields in groups.items():
        s = tables[ds]
        for part in s.get("parts", [s]):
            part["fields"] = {k: part["fields"][k] for k in sorted(fields)}
        extra["_allocation_" + ds] = s
    result["tables"] = extra
    return result


def named_shares(schema, inv):
    """Recognise an unambiguous sequence Role1, Role2, ..., named share text."""
    found = []
    for dataset, parts in schema.items():
        if len(parts) != 1:
            continue
        part = parts[0]
        sheet = inv["sheets"][part["source"]]
        cols = {i: (key, kind, title) for key, (i, kind, title) in part["columns"].items()}
        for ix, title, filled, distinct, examples in sheet.get("columns", []):
            if (
                not filled
                or ix not in cols
                or cols[ix][1] != "text"
                or not re.fullmatch(r"(角色)?(分配比例|分配份额)", title.strip())
            ):
                continue
            if not examples or not all(
                re.fullmatch(
                    r"\s*[^0-9%％,，、;；]+\s*\d+(?:\.\d+)?\s*[%％](?:\s*[,，、;；]\s*[^0-9%％,，、;；]+\s*\d+(?:\.\d+)?\s*[%％])*\s*",
                    s,
                )
                for s in examples
            ):
                continue
            last = cols.get(ix - 1)
            suffix = re.fullmatch(r"(.+?)([2-9])", last[2]) if last else None
            if not suffix:
                continue
            role, size = suffix[1], int(suffix[2])
            sequence = [cols.get(c) for c in range(ix - size, ix)]
            if any(not col or col[2] != role + str(i) for i, col in enumerate(sequence, 1)):
                continue
            found.append(
                dict(
                    dataset=dataset,
                    role=role,
                    names=[c[0] for c in sequence],
                    text_share=cols[ix][0],
                    source=part["source"],
                    column=ix,
                    example=examples[0],
                    observed=filled,
                )
            )
    return found


def apply_named_shares(members, candidates):
    members = copy.deepcopy(members)
    for candidate in candidates:
        member = members.get(candidate["role"])
        if not member or member.get("dataset") != candidate["dataset"]:
            continue
        pairs = member.get("pairs", [])
        expected = candidate["text_share"]
        if (
            [item.get("name") for item in pairs] != candidate["names"]
            or any("share" in item for item in pairs)
            or member.get("text_share", expected) != expected
        ):
            raise NeedEvidence(
                f"{candidate['source']} 第 {candidate['column']} 列有带姓名的分配比例，需核实名单列与比例列对应关系。"
            )
        member["text_share"] = expected
    return members


async def run_distribution(
    client, model, inv, binding, sources, draft, approved_id, objects, save, *, attempts=6, feedback=None
):
    task = dict(scope=inv["scope"], key_fields=binding["keys"])
    schema = selected_schema(binding, inv)
    task["available_tables"] = {
        n: [part["file"], {k: v[2] for k, v in part["columns"].items()}]
        for n, parts in schema.items()
        for part in parts[:1]
    }
    task["evidence"] = [
        x
        for x in source_lines(inv)
        if re.search(
            "分配|比例为|按名|未分|全期口径|名单|姓名|员工|份额|舍入|同名|项目编号|四键|人名|缺比例", x
        )
    ][:42]
    task["distribution"] = binding.get("distribution")
    task.pop("coverage", None)
    task["available_metrics"] = {
        k: [v[0], list(dict.fromkeys(str(obj["metrics"][v[0]]) for obj in objects))[:10]]
        for k, v in draft["metrics"].items()
        if len(set(str(obj["metrics"][v[0]]) for obj in objects)) <= 12
    }
    task["other_metrics"] = {k: v[0] for k, v in draft["metrics"].items() if k not in task["available_metrics"]}
    rates = dict(
        scope=inv["scope"],
        dimensions={
            k: [v[0], list(dict.fromkeys(obj["metrics"][v[0]] for obj in objects))]
            for k, v in draft["metrics"].items()
            if k in task["available_metrics"]
            and any(
                isinstance(obj["metrics"][v[0]], bool) or re.search("[A-Za-z一-龥]", str(obj["metrics"][v[0]]))
                for obj in objects
            )
        },
        key_fields=binding["keys"],
        distribution=task["distribution"],
        evidence=task["evidence"],
    )
    rates["tables"] = {
        name: txt for name, txt in inv["documents"].items() if name.lower().endswith((".pptx", ".docx"))
    }
    rates["small"] = {k: t["rows"] for k, t in inv["sheets"].items() if "rows" in t}
    rate_prompt = """你只负责本批适用的制度层角色分配率。对原文中每一张角色比例表分别读取适用部门、原文行、列、区域例外，不能只读一张表覆盖所有部门。同一角色可能有不同机构适用值，必须按dimensions实际分类判断，覆盖全部。只返回 {"rates":{"角色中文名":"小数形式的适用比例表达式"},"proof":"按原始表逐一列出各分类的百分数"}。不处理名单个人份额。表达式用 iff(条件,是,否)，M.指标代号或K.键，== 比较，in ['x','y']，and or，真布尔可直接判断，中文角色名用简体。不允许编造缺失依据，若所有金额归唯一员工，也应给出该角色。所有比例逐项来自原件，逐类合计为1。"""
    rate_answer = require_answer(
        await model.request("role_rates", rate_prompt, rates, review=True, maximum=3500)
    )
    save("role-rates", rate_answer)
    from .calculation_matrix import resolve

    selected = await resolve(model, inv, rates, draft, objects, rate_answer["rates"], save)
    if selected:
        rate_answer["rates"] = selected
    task["roles"] = list(rate_answer["rates"])
    task["named_shares"] = named_shares(schema, inv)
    save("named-share-evidence", task["named_shares"])
    task.pop("available_metrics")
    task.pop("other_metrics")
    prompt = """你只负责分配表的人员绑定和舍入。不得改变roles中的角色名称或编写费率。返回 {"members":{"角色名":人员配置对象},"rounding":{"when":"after_sum","digits":2}}。
    按每个角色返回人员配置对象。整项挂账的只给 {"kind":"pending","label":"角色名未分配"}。其他角色必须给 kind 为 columns 或 rows，dataset 为 available_tables 中真实表别名，match 是表内字段别名到 K.分组键名的映射，必须遵照完整分组粒度含期间。pairs 为对象列表，name=姓名字段别名，share=纯数值份额字段别名（不适用请省略），id可选。若列为姓名+百分比文字，只能用 text_share 指出该列别名，绝不能填入 pairs 内的share，回退姓名列放入pairs仅带name。文字存在则由文字决定，空值才回退。还要有 missing_share=single 和 default_share="1"（仅单一姓名确定100%时用）或 missing_share=error/equal/remaining_equal。missing=error/pending，pending时pending_label为该角色对应的未分配去向全名。duplicates=error/identical/sum。原文没有依据不得随意猜测。所有依据来自本批，不按遗漏信息做假设。"""
    prompt += " 人员舍入按原文选择 after_sum（按人汇总后）、per_record（各记录先舍入）、none（不舍入）。"
    if feedback:
        task["feedback"] = feedback
    seen = set()
    for i in range(attempts):
        answer = require_answer(await model.request("allocation", prompt, task, maximum=4200, review=True))
        if not isinstance(answer.get("members"), dict) or sorted(answer["members"]) != sorted(task["roles"]):
            task["feedback"] = "members 角色必须与 roles 完全一致，每个提供真实人员配置。"
            continue
        try:
            members = apply_named_shares(answer["members"], task["named_shares"])
        except NeedEvidence as issue:
            task.update(previous=answer, feedback=str(issue))
            continue
        roster = dict(
            roles={
                name: dict(rate=rate, recipients=members[name]) for name, rate in rate_answer["rates"].items()
            },
            rounding=answer["rounding"],
        )
        save(f"roster-{i}", roster)
        key = fingerprint(roster)
        if key in seen:
            raise NeedEvidence("分配方案未产生变化，保留当前总额版本。")
        seen.add(key)
        try:
            allocation = compile_allocation(draft, roster, binding, sources)
        except (ValueError, KeyError, TypeError) as exc:
            result = dict(
                status="invalid", error=dict(kind="compile", message=type(exc).__name__ + " " + str(exc)[:420])
            )
        else:
            save("allocation", allocation)
            result = await client.call("bonus_allocate", basis_id=approved_id, allocation=allocation)
            if result.get("basis_id") != approved_id:
                raise NeedEvidence("分配回执缺少正确的总额版本。")
        if (
            result.get("status") == "calculated"
            and result.get("stage") == "allocation"
            and result.get("result_id")
        ):
            save("distribution", result)
            return result, roster, allocation
        save(f"failure-{i}", result)
        task.update(previous=answer, feedback=result.get("error", "未返回确认版本"))
    raise NeedEvidence("分配未通过。总额版本继续保留。")
