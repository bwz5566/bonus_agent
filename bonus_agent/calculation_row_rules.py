"""Build single-row computations from verified unique links and source rate grids."""

from __future__ import annotations

import copy
import re
from decimal import Decimal
from itertools import combinations

from bonus_core.calculator.tables import read_tables

from .calculation_author import _LOOKUPS, _RULES
from .calculation_grain import free_fields
from .calculation_planner import selected_schema
from .calculation_run import NeedEvidence, require_answer


def percentage(s):
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(%|％|\(Excel比例\))\s*", s)
    if not m:
        return None
    return str(Decimal(m[1]) / (1 if m[2].startswith("(") else 100))


def grids(inv):
    candidates = []
    for file, doc in inv["documents"].items():
        lines = doc.splitlines()
        for i, line in enumerate(lines):
            marker = re.match(r"^(段\d+|第\d+页)\s+(\|.*\|)$", line)
            if not marker:
                continue

            def parse(row):
                return [s.strip() for s in row.strip().strip("|").split("|")]

            header = parse(marker[2])
            rows = [header]
            for row in lines[i + 2 :]:
                if not row.startswith("|"):
                    break
                rows.append(parse(row))
            candidates.append((file + " " + marker[1], rows))
    for code, s in inv["sheets"].items():
        if "rows" in s:
            candidates.append((code + " " + s["sheet"], s["rows"]))
    result = {}
    for source, rows in candidates:
        if len(rows) < 3 or len(rows[0]) < 4 or not all(len(r) == len(rows[0]) for r in rows):
            continue
        ratecols = [
            j
            for j in range(1, len(rows[0]))
            if sum(percentage(r[j]) is not None for r in rows[1:]) >= (len(rows) - 1) * 0.7
        ]
        if not ratecols or min(ratecols) < 2:
            continue
        result["G" + str(len(result) + 1)] = dict(source=source, header=rows[0], body=rows[1:], rates=ratecols)
    return result


def line_pairs(files, inv, b):
    by_name = {p.name: p for p in files}
    main = b["tables"][b["primary"]]["source"]
    first = inv["sheets"][main]

    def read(t):
        file = by_name[t["name"]]
        return read_tables(file.name, file.read_bytes())["sheets"][t["sheet"]][1:]

    pairs = []
    primary = None
    for code, s in inv["sheets"].items():
        if code == main or s["count"] != first["count"] or s["count"] < 3:
            continue
        if primary is None:
            primary = read(first)
        other = read(s)

        def candidates(sheet, primary=primary):
            return {
                label: n
                for n, label, pop, nval, examples in sheet.get("columns", [])
                if label and pop == len(primary) and nval > 1 and "(formula)" not in examples
            }

        a = candidates(first)
        z = candidates(s)
        names = sorted(
            a.keys() & z.keys(), key=lambda k: (not re.search("单号|项次|编号|行号|单据|订单", k), a[k])
        )[:24]
        links = []
        for size in [1, 2]:
            for tup in combinations(names, size):

                def tokens(table, cols, tup=tup):
                    return {tuple(str(row[cols[k] - 1]) for k in tup) for row in table}

                p = tokens(primary, a)
                if len(p) == len(primary) and p == tokens(other, z):
                    links.append([[k, a[k], z[k]] for k in tup])
                if len(links) >= 6:
                    break
            if links:
                break
        if links:
            pairs.append(dict(primary=main, other=code, count=len(primary), verified_one_to_one=links))
    return pairs


def focused(inv):
    evidence = {}
    for file, txt in inv["documents"].items():
        lines = txt.splitlines()
        if len(txt) > 5000:
            words = inv["scope"].get("award", "")
            lines = [
                x
                for x in lines
                if (words and words in x) or "☑" in x or re.search("负数|负毛利|亏损|没有奖金|无对应|不计奖", x)
            ]
        evidence[file] = [x for x in lines if "☐" not in x and "|" not in x]
    return dict(
        scope=inv["scope"],
        steps={
            k: s["rows"]
            for k, s in inv["sheets"].items()
            if "rows" in s and not any(percentage(c) is not None for row in s["rows"] for c in row)
        },
        documents=evidence,
    )


async def row_inputs(model, inv, b, pairs, save):
    task = focused(inv)
    schema = selected_schema(b, inv)
    task.update(
        initial_bindings=schema,
        proven_links=pairs,
        main=b["primary"],
        types={
            k: [
                (r[0], r[1], r[4][:1])
                for r in t.get("columns", [])
                if r[0]
                in {
                    v[0]
                    for parts in schema.values()
                    for s in parts
                    if s["source"] == k
                    for v in s["columns"].values()
                }
            ]
            for k, t in inv["sheets"].items()
        },
    )
    prompt = """核对逐单明细的主键和跨表关联。proven_links 列出了两张明细表经逐行检查完全一一对应且不重复的列组合，每项是[原表头,主表列号,对方列号]。每对表选择有单据意义的组合来匹配逐行取数，不能用客户或品类代替实际单据明细。非明细表必须沿用实际业务键；注意辅助编码对应表，避免直接删除前导零。返回 {"links":[{"primary":"主表别名","other":"对方表别名","index":从1开始的组合位置}],"joins":"其他表的关联途径和筛选口径"}。禁止编写金额公式。"""
    links = require_answer(await model.request("line_keys", prompt, task, review=True, maximum=1400))
    save("line-keys", links)
    b = copy.deepcopy(b)
    joins = {}
    for entry in links.get("links", []):
        a, z = entry["primary"], entry["other"]
        cand = next(
            x
            for x in pairs
            if x["primary"] == b["tables"][a]["source"] and x["other"] == b["tables"][z]["source"]
        )
        n = entry["index"]
        if type(n) != int or n < 1 or n > len(cand["verified_one_to_one"]):
            raise NeedEvidence("明细关联列不存在。")
        fields = {}
        for j, (label, i1, i2) in enumerate(cand["verified_one_to_one"][n - 1]):
            aliases = []
            for name, ix in [(a, i1), (z, i2)]:
                f = b["tables"][name]["fields"]
                alias = next(
                    (k for k, v in f.items() if v[0] == ix and v[1] in ("id", "text")), "line_key_" + str(ix)
                )
                if alias in f and f[alias][1] == "text":
                    f[alias][1] = "id"
                if alias in f and f[alias] != [ix, "id"]:
                    raise NeedEvidence("明细键别名冲突。")
                f[alias] = [ix, "id"]
                aliases.append(alias)
            fields[aliases[1]] = aliases[0]
        joins[z] = fields
    task.update(initial_bindings=selected_schema(b, inv), explicit_join=joins, other_joins=links["joins"])
    spec = (
        _RULES
        + _LOOKUPS
        + """
    现在主表每一行是一个单独核算对象。返回 {"where":"主表行筛选","fields":{"指标代号":["中文名称","主表字段英文别名"]},"metrics":{"取数指标代号":["中文名称","q查找表达式","依据"]}}。
    fields 映射主表每个有用字段，一定包含明细关联键，程序会把它们自动取为M.代号。metrics 只写全部参考表的唯一查找、期间内累计与月均取数，不要写主表列、年龄、等级、比例、奖金。所有 q() 的match右侧逐个使用 M.指标代号，不能写F。explicit_join 中每个辅助表均要使用指定的一一对应完整匹配字段，不得用其他字段替代。若有对应关系表，应读其映射后再关联其他参考表。复合匹配包含所有键。主表金额保留原始精度。"""
    )
    for i in range(3):
        answer = require_answer(await model.request("line_inputs", spec, task, review=True, maximum=3900))
        save("line-inputs-" + str(i), answer)
        try:
            ms = {}
            for mid, (title, col) in answer["fields"].items():
                if col not in b["tables"][b["primary"]]["fields"]:
                    raise ValueError("主表缺少 " + col)
                ms[mid] = [title, "q('$project','unique',F." + col + ")", b["primary"] + " · " + col]
            for name, link in joins.items():
                for to, orig in link.items():
                    if not any(v[1] == orig for v in answer["fields"].values()):
                        raise ValueError("缺少主表明细键 " + orig)
                    if not any(name in v[1] and to in v[1] for v in answer["metrics"].values()):
                        raise ValueError("未在 " + name + " 查询中采用唯一键 " + to)
            if set(ms) & set(answer["metrics"]):
                raise ValueError("指标代号重复。")
            ms.update(answer["metrics"])
            data = dict(where=answer["where"], metrics=ms)
            invalid = free_fields(data)
            if invalid:
                raise ValueError(f"禁止在查询外用F，问题位置 {invalid}")
            return dict(binding=b, inputs=data)
        except (ValueError, KeyError, TypeError) as e:
            task.update(previous=answer, error=str(e))
    raise NeedEvidence("需要重新核实原件行号关联。")
