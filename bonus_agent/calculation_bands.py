"""Read monetary tiers and ratio bands directly from native tables."""

import re
from decimal import Decimal as D

from .calculation_evidence import percent, tables
from .calculation_run import NeedEvidence, require_answer


def amount_steps(rows, index):
    result = []
    for row in rows:
        match = re.fullmatch(
            r"(\d+(?:\.\d+)?)\s*([万亿]?)\s*(?:[-~–至](\d+(?:\.\d+)?)\s*([万亿]?)|(以上|以下))",
            row[0].replace(",", ""),
        )
        if not match:
            raise NeedEvidence(f"阶梯下界需要确认 {row[0]}。")
        a, u, b, w, side = match.groups()
        scale = {"": 1, "万": 10000, "亿": 100000000}
        edge = D(a) * scale[u or w or ""]
        lower = 0 if side == "以下" else edge
        upper = None if side == "以上" else edge if side == "以下" else D(b) * scale[w or u or ""]
        result.append((lower, upper, percent(row[index])))
    result.sort()
    if (
        not result
        or result[0][0] != 0
        or result[-1][1] is not None
        or any(x[1] != y[0] for x, y in zip(result, result[1:]))
    ):
        raise NeedEvidence("阶梯原文有重叠或遗漏。")
    return [[str(lower), str(rate), i == 0] for i, (lower, _, rate) in enumerate(result)]


def limits(labels):
    bounds = []

    def nums(s):
        return [D(x) / 100 for x in re.findall(r"\d+(?:\.\d+)?", s) if x]

    for left, right in zip(labels, labels[1:]):
        a, b = nums(left), nums(right)
        if not a or not b or max(a) != min(b):
            raise NeedEvidence(f"区间 {left} 和 {right} 边界不连续。")
        high = max(a)
        left = re.sub(r"\s+", "", left)
        right = re.sub(r"\s+", "", right)
        # Parentheses attached to the last number specify an inclusive upper limit.
        left_closed = bool(re.search(r"\d%?[（(]含[）)]$", left) or "≤" in left or "<=" in left)
        right_closed = bool(re.match(r"\d+(?:\.\d+)?%?[（(]含[）)]", right))
        if left_closed and right_closed:
            raise NeedEvidence(f"{high} 同时被标记为两个区间的端点。")
        if not left_closed and not right_closed and "<" not in left and "＜" not in left:
            raise NeedEvidence(f"{left} 与 {right} 的等号归属不明确。")
        bounds.append(("<=" if left_closed else "<", str(high)))
    return bounds


def intervals(value, labels, values):
    if len(values) != len(labels) or not labels:
        raise NeedEvidence("系数个数与区间数不同。")
    vals = [str(D(x)) for x in values]
    out = vals[-1]
    for (op, bound), low in reversed(list(zip(limits(labels), vals[:-1]))):
        out = f"iff({value}{op}{bound},{low},{out})"
    return out


def margin_formula(rows, col):
    low = str(D(rows[-1][col]))
    prev = None
    for r in reversed(rows[:-1]):
        match = re.search(r"[（(]\s*含\s*(\d+(?:\.\d+)?)%", r[0])
        if not match:
            raise NeedEvidence(f"毛利率区间下界不明确 {r[0]}")
        edge = D(match[1]) / 100
        if prev is not None and edge <= prev:
            raise NeedEvidence("毛利系数区间顺序不一致。")
        prev = edge
        low = f"iff(M.margin>={edge},{D(r[col])},{low})"
    return low


def index_tables(inv):
    tiers, adjust, margin = {}, {}, {}

    def slot(index, page):
        code = page
        suffix = 1
        while code in index:
            suffix += 1
            code = f"{page}_{suffix}"
        return code

    for f, p, g in tables(inv):
        lines = inv["documents"][f].splitlines()
        labels = []
        on = False
        for line in lines:
            if line.startswith("第") and re.match(r"第\d+页", line):
                on = line.startswith(f"第{p}页 ")
            if on and "|" not in line:
                labels.append(line)
        title = " ".join(labels)
        if re.search("阶梯|阶梯率|級距", g[0][0]) and all("%" in x for x in g[1][1:]):
            new = next((i for i, x in enumerate(g[0]) if "新" in x), None)
            old = next((i for i, x in enumerate(g[0]) if "老" in x or "旧" in x), None)
            if not new or not old or new == old:
                raise NeedEvidence("新旧项目费率列需要确认。")
            tiers[slot(tiers, f"T{p}")] = dict(source=f + " 第" + str(p) + "页", title=title, grid=g, new=new, old=old)
        if "毛利" in g[0][0]:
            for j, titlecol in enumerate(g[0][1:], 1):
                margin[slot(margin, f"C{p}_{j}")] = dict(
                    source=f + " 第" + str(p) + "页", title=titlecol, rows=g[1:], column=j
                )
        if (
            not g[0][0]
            and all("%" in x for x in g[0][1:])
            and all(re.fullmatch(r"\d+(\.\d+)?", v) for row in g[1:] for v in row[1:])
        ):
            for j, row in enumerate(g[1:], 1):
                adjust[slot(adjust, f"A{p}_{j}")] = dict(
                    source=f + " 第" + str(p) + "页", title=title, field=row[0], labels=g[0][1:], values=row[1:]
                )
    return tiers, adjust, margin


def classification_packet(inv, b, params):
    from .calculation_conditions import probes
    from .calculation_director import review_bindings, review_evidence

    tiers, adj, margin = index_tables(inv)
    inputs = b["tables"]["primary"]
    labels = set()
    for part in inputs.get("parts", [inputs]):
        ix = part["fields"]["region"][0]
        col = next(x for x in inv["sheets"][part["source"]]["columns"] if x[0] == ix)
        if col[3] > len(col[4]):
            raise NeedEvidence("未列全实际分类，请扩大原件分类核查范围。")
        labels.update(col[4])
    # Dormant rules must not introduce new tariff requirements for absent groups.
    rules = [r for r in params["exceptions"] if r["when_false"] in labels]
    fields = {"region", *(rule["key"] for rule in rules)}
    bindings = review_bindings(inv, {"tables":{"primary": inputs}})["primary"]
    for part in bindings:
        if fields - part["columns"].keys():
            raise NeedEvidence(f"《{part['file']}》缺少分类规则引用的分组字段，请核对来源。")
        part["columns"] = {k: v[:3] for k, v in part["columns"].items() if k in fields}
    labels.update(r["when_true"] for r in rules)
    choices = {f"D{i}": k for i, k in enumerate(sorted(labels))}
    focus = "阶梯 适用范围 例外 区域指定 其他指标 毛利系数 预算为 " + " ".join(choices.values())
    return dict(
        scope=inv["scope"],
        bindings=bindings,
        categories=choices,
        exceptions=rules,
        probes=probes(rules),
        tariffs={k: x["title"] for k, x in tiers.items()},
        margins={k: x["title"] for k, x in margin.items()},
        sources={k: v["source"] for group in (tiers, margin, adj) for k, v in group.items()},
        coefficients={k: [x["title"], x["field"]] for k, x in adj.items()},
        clauses=review_evidence(None, inv, focus, 14),
    )


def _markers(name):
    # Compare codes as whole identifiers, never as substrings of longer codes.
    return re.findall(r"[a-z][a-z0-9]+|[\u4e00-\u9fff]{2,}", str(name).casefold())


def _conflict(label, selected, titles, rules):
    """Flag competing sources. A shared identifier alone never implies an error."""
    terms = _markers(label)
    if not terms:
        return None
    candidates = {code: set(_markers(title)) for code, title in titles.items()}
    # Prefer a more specific suffix over the common family code.
    for term in reversed(terms):
        hits = [code for code, tokens in candidates.items() if term in tokens]
        if len(hits) == 1:
            if hits[0] != selected:
                return hits[0]
            break
    # Some titles also mention the other branch. Compare only the two
    # sibling labels. Require an actual competing title, not just a shared ID.
    for rule in rules:
        scope = {rule["when_false"], rule["when_true"]}
        if label not in scope:
            continue
        other = set(_markers(next(iter(scope - {label})))) - set(terms)
        selected_terms = candidates[selected]
        hits = selected_terms.intersection(terms)
        if not hits or not selected_terms.intersection(other):
            continue
        # An explicit joint heading can coexist with a separate source.
        shared = str(titles[selected]).casefold()
        if any(re.search(re.escape(left) + r"\s*(?:和|与|、|/|&)\s*" + re.escape(right)
                         + r"\s*(?:共用|共同适用|共享)", shared)
               for a in hits for b in other for left, right in ((a,b),(b,a))):
            continue
        alternatives = [code for code, tokens in candidates.items()
                        if hits <= tokens and tokens.isdisjoint(other)]
        if len(alternatives) == 1:
            return alternatives[0]
    return None


def check_classification(answer, packet):
    from .calculation_conditions import examples, explanation
    from .calculation_contracts import Findings, text

    labels = packet["categories"]
    rules = packet.get("exceptions", [])
    report = Findings(answer)
    fail, entries = report.add, report.entries

    for key, pair in entries("categories", labels).items():
        label = labels[key]
        if not isinstance(pair, list) or len(pair) != 2:
            fail("categories", key, "pair", f"「{label}」需要阶梯表和毛利列两个编号。")
            continue
        for code, names, kind, title in (
            (pair[0], packet["tariffs"], "tariff", "阶梯表"),
            (pair[1], packet["margins"], "margin", "毛利列"),
        ):
            if not text(code) or code not in names:
                fail("categories", key, kind, f"「{label}」的{title}编号 {str(code)[:36]} 不存在。")
                continue
            rival = _conflict(label, code, names, rules)
            if rival:
                fail("categories", key, kind,
                     f"「{label}」选了{title} {code}，另有更匹配的标题。请对照 {rival}「{str(names[rival])[:54]}」。")
    columns = entries("coefficients", ["region", "customer", "reserve", "arrears"])
    if len(packet["coefficients"]) != 4:
        fail("coefficients", None, "coverage", "原表系数未能与所需的四项对应。")
    for key, code in columns.items():
        if not text(code) or code not in packet["coefficients"]:
            fail("coefficients", key, "reference", f"{key} 的系数列不在原表中。")
        elif list(columns.values()).count(code) > 1:
            fail("coefficients", key, "duplicate", f"{key} 与其他系数重复使用 {code}。")
    if rules:
        # The only accepted proof is an executable prediction for every outcome.
        # Never use an arbitrary natural-language description as a decision.
        proof = answer.get("proof")
        if not isinstance(proof, dict) or not proof.keys() & packet["probes"].keys():
            fail("proof", None, "shape", "没有给出条件成立和不成立时各自归入的类别，无法核对选表方向。")
            results = {}
        else:
            results = entries("proof", packet["probes"])
        for code, rule, sample, wanted in examples(rules):
            if code in results:
                selected = results[code]
                if not text(selected) or labels.get(selected) != wanted:
                    fail("proof", code, "condition",
                         f"{code} {explanation(rule, sample, wanted)}，收到 {str(selected)[:40]}。")
    elif not text(answer.get("proof")):
        fail("proof", None, "shape", "请给出原表对应依据。")
    report.finish()


def verified_selection(packet, answer):
    from .calculation_conditions import examples, explanation
    check_classification(answer, packet)
    mapping = {label: answer["categories"][k] for k, label in packet["categories"].items()}
    audit = []
    for code, rule, sample, label in examples(packet["exceptions"]):
        audit.append(dict(probe=code, rule=rule, example=sample, category=label, selected=mapping[label],
                          explanation=explanation(rule, sample, label)))
    reasons = [item["explanation"] for item in audit]
    for label, (t, c) in mapping.items():
        reasons.append(f"「{label}」使用 {t} {packet['sources'][t]}，{c} {packet['margins'][c]}")
    return dict(mapping=mapping, adjustments=answer["coefficients"], checks=audit, proof="。".join(reasons))


async def classify(model, inv, b, params, save):
    packet = classification_packet(inv, b, params)
    if len(packet["coefficients"]) != 4 or not packet["tariffs"] or not packet["margins"]:
        raise NeedEvidence("没有找到可核对的阶梯表、毛利表或四项独立系数，请核实原表版本与适用范围。")
    prompt = """仅选择费率来源，不要抄费率。categories 是最终类别，每个 D 编号独立选阶梯表和毛利列，不再套用例外。允许有依据的共用。根据原表标题、条款和已确认口径核对，依据冲突或不足返回 question。
返回 {"categories":{"D编号":["阶梯表ID","毛利列ID"]},"coefficients":{"region":"区域任务的A编号","customer":"客户任务的A编号","reserve":"库存的A编号","arrears":"逾期的A编号"},"proof":核对结果}。"""
    if packet["probes"]:
        prompt += """
exceptions 按原类别 when_false 限定。比较 value 与 operand，eq 表示等于，ne 表示不等于。成立改为 when_true，不成立保留原类别。applies_to 是算子拟使用新类别的指标，其他仍按原类别。先用 quote、clauses、bindings 及本批答复核实方向和范围，有冲突返回 question。逐条独立核对 probes（假设正反例，不是业务记录），rule 从 1 开始。proof 只交 {"Q编号":"最终D编号"}，每个示例一项，不附加说明。"""
    else:
        prompt += " proof 用简短文字说明原表对应依据。"
    answer = require_answer(await model.request("physical_classification", prompt, packet, review=True, maximum=2400))
    result = verified_selection(packet, answer)
    save("bound-rates-0", answer)
    return result
