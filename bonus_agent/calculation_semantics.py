"""Executable semantic checks derived from this case's own rules and source rows."""
from __future__ import annotations

import ast
import copy
import re
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation, localcontext

from .calculation_contracts import expect, member, names
from .calculation_director import evidence_index, field_examples
from .calculation_examples import quantity, validate_examples
from .calculation_expression import metric_refs, reference, reference_name
from .calculation_run import NeedEvidence, TrialFailure, fingerprint, require_answer

_NUM = r"[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_PERCENT = re.compile(rf"({_NUM})\s*[%％]")
_ROW = re.compile(r"第\s*(\d+)\s*行")


def literals(line):
    return {m.group().strip() for m in re.finditer(_NUM + r"(?:\s*[%％])?", line)}


def decimal(value):
    token = str(value).strip().replace(",", "")
    if token.endswith(("%", "％")):
        return Decimal(token[:-1]) / 100
    return Decimal(token)


def direct_fields(metrics):
    result = {}
    for k, (_, expr, *_) in metrics.items():
        try:
            root = ast.parse(expr.strip(), mode="eval").body
        except (SyntaxError, ValueError):
            continue
        if (isinstance(root, ast.Call) and isinstance(root.func, ast.Name) and root.func.id == "q"
                and len(root.args) == 3 and not root.keywords
                and all(isinstance(x, ast.Constant) for x in root.args[:2])
                and [x.value for x in root.args[:2]] == ["$project", "unique"]):
            field = reference_name(root.args[2], "F")
            if field is not None:
                result[k] = field
    return result


def ratio_inputs(metrics, samples):
    ratios = {}
    for k, (_, expr, *_) in metrics.items():
        try:
            root = ast.parse(expr.strip(), mode="eval").body
        except (TypeError, SyntaxError):
            continue
        if not isinstance(root, ast.Call) or ast.unparse(root.func) != "q" or len(root.args) < 3:
            continue
        ds, agg, val = root.args[:3]
        if not (isinstance(ds, ast.Constant) and isinstance(agg, ast.Constant) and
                agg.value in ("unique", "first", "max", "min", "avg") and
                reference_name(val, "F") is not None):
            continue
        facts = samples.get(ds.value, {}).get(reference_name(val, "F"), [])
        if facts and all(f["kind"] == "ratio" and any(
                re.search(r"Excel比例|[%％]", str(x)) for x in f["raw"]) for f in facts):
            ratios[k] = facts
    return ratios


def validate_checks(a, p):
    for label in ("units", "groups", "axes"):
        seen = set()
        for test in a[label]:
            expect(isinstance(test, dict), label, "检查项需为对象。")
            member(label, test.get("ref"), p["evidence"])
            line = p["evidence"][test["ref"]]["text"]
            mid = test.get("metric")
            if label == "axes":
                member(label, test.get("output"), p["outputs"])
                for tag in ("use", "avoid"):
                    member(label, test.get(tag), p["metrics"])
                expect(test["use"] != test["avoid"], label, "适用字段和禁止借用的字段必须不同。")
                key = (test["output"], test["avoid"])
            else:
                member(label, mid, p["derived"])
                key = mid
                if label == "units":
                    member(label, test.get("input"), p["ratios"])
                    values = test.get("limits")
                    expect(names(values) and values and all(
                        _PERCENT.fullmatch(x) and x in literals(line) for x in values
                    ), label, "界限必须逐字取自原文带百分号的分档，不能用无单位数值。")
                    key = (mid, test["input"])
                if label == "groups":
                    member(label, test.get("measure"), p["direct"])
                    keys = test.get("keys")
                    expect(names(keys) and keys, label, "分组键不能为空。")
                    for k in keys:
                        member(label, k, p["direct"])
                    div = test.get("divisor")
                    expect(type(div) is int and div > 0 and (div == 1 or re.search(
                        rf"(?:[÷/]|除以|除)[\s（(]*{div}(?![\d.])", line
                    )), label, "除数必须有明确的原文算式。无除法填1。")
                    expect(test["measure"] not in keys, label, "不能把汇总数量本身作为分组键。")
            expect(key not in seen, label, "不可用多条相互竞争的约束覆盖同一条件。")
            seen.add(key)
    validate_examples(a["examples"], p)
    for row in p.get("required_rows", []):
        rows = {v["metric"] for v in a["examples"] if v["row"] == row}
        expect(bool(rows) and (not p["outputs"] or bool(rows & p["outputs"].keys())), "examples",
               f"第{row}行是原文标明的实单算例，请核对原文列出的奖金输出及计算基数。")


_TESTS = """作为独立核算 Agent，先从本案原文制定程序能执行的检查。只看指标名称、实测字段和原文，不猜公式。返回
{"units":[{"metric":"分档指标代号","input":"ratios中的小数比例输入","limits":["原文的百分数边界"],"ref":"R编号"}],
"groups":[{"metric":"分组后评级的代号","measure":"direct中被求和的指标","keys":["direct中分组用的指标"],"divisor":1,"ref":"R编号"}],
"axes":[{"output":"输出编号","use":"本输出必须依赖的输入日期等原始指标","avoid":"另一输出独用的相似指标","ref":"R编号"}],
"examples":[{"row":123,"metric":"outputs或metrics中的代号","value":"带符号和单位的原文数字","ref":"R编号"}]}。
只输出这四个列表，不适用给空列表。units仅用于百分比原值直接分档，limits保留百分号。groups仅用于按主表键汇总全部有效行求和或求和后除以原文固定除数，再按结果分级，除数1表示无除法。
不同输出按不同维度时，分别用axes指定互斥取数，use和avoid选能追溯至原始不同字段的指标，不能禁用公用字段。不可把不同渠道各自允许的多套规则强制统一。
examples仅限原文明示、可在同一张主表定位的实单，不用假设或说明性举例。核对required_rows，提取该行每项有明确金额的输出及可确定的原始比率、计算基数，绝不把未绑定的统计量当成本行字段。引用一个R编号，值要原文照录。若资料矛盾请返回question。"""


def check_task(memory, inv, data, config):
    refs = evidence_index(inv)
    fields = field_examples(inv, data["binding"])
    inputs = data["inputs"]["metrics"]
    primary = fields.get(data["binding"]["primary"], {})
    ratios = ratio_inputs(inputs, dict(fields, **{"$project": primary}))
    outputs = {x.get("alias", f"pay_{i+1}"): x["name"] for i, x in enumerate(config["outputs"])}
    evidence = {}
    for s in ("formulas", "rates", "verification"):
        evidence.update(memory.get("pins", {}).get(s, {}))
    def priority(item):
        _, ref = item
        line = ref["text"]
        if "☑" in line or _ROW.search(line):
            return 0
        if ref["source"] in inv["sheets"] or _PERCENT.search(line):
            return 1
        if re.search("分组|汇总|分别按|计算基数|维度|方可|除以|÷", line):
            return 2
        return 3

    for code, ref in sorted(refs.items(), key=priority):
        line = ref["text"]
        if "☐" in line:
            continue
        if code not in evidence and sum(len(x["text"]) for x in evidence.values()) + len(line) <= 10000:
            evidence[code] = ref
    # Do not mistake a hypothetical or a multi-row example for an observed line.
    example_rows, required = [], []
    for ref in evidence.values():
        line = ref["text"]
        rows = _ROW.findall(line)
        if len(rows) != 1 or re.search("假设|假如|虚构|模拟|若按|如按|假定|若为", line):
            continue
        n = int(rows[0])
        example_rows.append(n)
        if (re.search(r"例.{0,20}第\s*\d+\s*行", line) and
                re.search(r"奖金|应发|奖励|应计", line) and len(_PERCENT.findall(line)) and
                len(re.findall(r"\d+\.\d{2,}", line)) >= 2):
            required.append(n)
    task = dict(scope=inv["scope"], evidence=evidence, direct=direct_fields(inputs), ratios=ratios,
                metrics={k: d[0] for k, d in {**inputs, **config["metrics"]}.items()},
                derived=list(config["metrics"]), outputs=outputs, example_rows=sorted(set(example_rows)),
                required_rows=sorted(set(required)))
    table = data["binding"]["tables"][data["binding"]["primary"]]
    if "parts" not in table:
        task["example_columns"] = {k: table["fields"][field][0] for k, field in task["direct"].items()
                                   if field in table["fields"]}
    return task


async def recover_group_check(host):
    """Retire a stale replan suggestion only after proving the unchanged draft."""
    from .calculation_author import merge
    from .calculation_director import evidence_index, route_history

    j = host.j
    if not j.has("interaction"):
        return False
    spec = host.identify()
    dialogue = host.model.dialogue
    card = dialogue._read()
    if (card["stage"] != "试算与验证" or "accept" not in card["choices"] or dialogue._reply(card)
            or not all(j.has(k) for k in ("line_sources", "classified", "aggregate-check", "semantic-checks"))):
        return False
    i = len(route_history(j, spec))
    if not j.has(f"direction-{i}") or not j.has(f"observed-failure-{i}"):
        return False
    choice = j.read(f"direction-{i}")
    failure = j.read(f"observed-failure-{i}")
    if choice.get("action") != "classify" or len(failure["errors"]) != 1:
        return False
    inv = j.checked("inventory", spec)
    refs = evidence_index(inv)
    tests = j.checked("semantic-checks", dict(inputs=inv["scope"], evidence=fingerprint(refs)))
    groups = [g for g in tests["groups"] if g["ref"] == choice["ref"]]
    if not groups or choice["ref"] not in refs:
        return False
    data, config = j.read("line_sources"), j.read("classified")
    base = merge(data["inputs"], dict(metrics=config["metrics"]))
    if fingerprint([failure["errors"], base["metrics"]]) != failure["signature"]:
        return False
    item = dict(choice, signature=failure["signature"], citation=refs[choice["ref"]],
                route=j.checked("mission", spec)["route"], failed=failure["errors"])
    if card["subject"] != fingerprint(item) or item["route"] != "rows":
        return False
    review = j.checked("aggregate-check", [base, tests["groups"]])
    if review["metrics"]:
        return False
    direct = direct_fields(data["inputs"]["metrics"])
    if not any(failure["errors"] == [dict(problem=f"{g['ref']} 的 {g['metric']} 未落实汇总。应检查分组键和除数，取值应为 {grouped_text(g, direct)}。")]
               for g in groups):
        return False
    if constrain(base, tests, data["inputs"]["metrics"], lambda *_: None) != base:
        return False
    if dialogue._read() != card or dialogue._reply(card):
        return False
    j.capture("revalidated-"+failure["signature"], dict(issue=card["issue_id"], groups=groups,
                                                       draft=fingerprint(base), proof=review["proof"]))
    (j.root/"interaction.json").replace(j.root/("archived-"+card["issue_id"]+".json"))
    return True


async def recover_examples(host):
    """Revalidate a saved, unanswered technical objection. Never answer on behalf of a user."""
    from .calculation_feedback import CONTRACT_VERSION, decision, digest, describe
    from .calculation_contracts import validate

    j = host.j
    if not j.has("interaction"):
        return False
    spec = host.identify()
    dialogue = host.model.dialogue
    card = dialogue._read()
    node = "semantic_checks"
    if (card["stage"] != describe(node) or card.get("details", {}).get("field") != "examples"
            or dialogue._reply(card) or "accept" not in card["choices"]
            or not all(j.has(k) for k in ("mission", "classified", "line_sources", "inventory"))):
        return False
    inv, memory = j.checked("inventory", spec), j.checked("mission", spec)
    for name in ("line_sources", "classified"):
        if (not j.has(name+"-checkpoint") or
                fingerprint(j.read(name)) != j.read(name+"-checkpoint")["output"]):
            return False
    task = check_task(memory, inv, j.read("line_sources"), j.read("classified"))
    options = dict(review=True, think=True, maximum=10500)

    def key(packet):
        return digest([CONTRACT_VERSION, dialogue.context, node, _TESTS, packet, options])

    # Older packets did not include the original column positions.
    for rid in dict.fromkeys([key(task), key({k: v for k, v in task.items() if k != "example_columns"})]):
        if not j.has("validation-"+rid):
            continue
        record = j.read("validation-"+rid)
        history = record["rejections"]
        if record["status"] != "rejected" or len(history) != 1 or history[0]["field"] != "examples":
            continue
        patch = j.checked("patch-"+rid+"-1", [rid, history])
        if patch.get("target") != "examples" or card["subject"] != fingerprint([rid, history, digest(patch)]):
            continue
        original = patch["proposal"]
        decision(node, original)
        validate(node, original, task)
        async def unchanged():
            return original
        new = key(task)
        cached = await j.step("candidate-response-"+new, new, unchanged)
        if cached != original or dialogue._read() != card or dialogue._reply(card):
            raise NeedEvidence("原始算例或确认状态有变化，请重新核实。")
        j.capture("revalidated-"+rid, dict(issue=card["issue_id"], request=new,
                                         examples=len(original["examples"]), proof=digest(original)))
        (j.root/"interaction.json").replace(j.root/("archived-"+card["issue_id"]+".json"))
        return True
    return False


async def obligations(model, j, inv, data, config):
    task = check_task(getattr(model, "memory", {}), inv, data, config)
    async def decide():
        return require_answer(await model.request("semantic_checks", _TESTS, task,
                                                  review=True, think=True, maximum=10500))
    # The same decision cannot be allowed to rewrite its own tests after
    # a failed trial. The journal is already isolated by the input manifest.
    pinned = dict(inputs=inv["scope"], evidence=fingerprint(evidence_index(inv)))
    tests = await j.step("semantic-checks", pinned, decide)
    validate_checks(tests, task)
    return tests


async def ordinary_checks(model, j, inv, binding, draft):
    metrics = draft["metrics"]
    inputs = {k: v for k, v in metrics.items() if v[1].lstrip().startswith("q(")}
    amount = draft["amount"].removeprefix("M.")
    derived = {k: v for k, v in metrics.items() if k not in inputs}
    tests = await obligations(model, j, inv, dict(inputs=dict(metrics=inputs), binding=binding),
                              dict(metrics=derived, outputs=[dict(alias=amount, name=metrics[amount][0])]))
    return await checked_formulas(model, j, inv, draft, tests, inputs, "formulas")


async def checked_formulas(model, j, inv, draft, tests, inputs, owner):
    """Make executable edits proposals. Keep the author's draft immutable on dissent."""
    from .calculation_decisions import weigh
    edits = []
    try:
        revised = constrain(draft, tests, inputs, lambda _, changes: edits.extend(changes))
    except NeedEvidence as error:
        raise Mismatch([dict(problem=str(error))], draft["metrics"]) from error
    j.capture("semantic-proposals", edits)
    if not edits:
        j.capture("semantic-edits", [])
        return draft
    anchors = list(dict.fromkeys(e["ref"] for e in edits))
    changes = {key: {e["metric"]: data["metrics"][e["metric"]][1] for e in edits}
               for key, data in (("before", draft), ("after", revised))}
    await weigh(model, inv, j.capture, label="formulas",
                purpose="原公式未通过已冻结的原文测试。逐项检查建议变更、原值单位和分组依据。修订不成立则退回重编。",
                candidates=changes, eligible=["after"], required=anchors, owners=(owner, "inputs"),
                facts=dict(checks=[t for k in ("groups", "units") for t in tests[k] if t["ref"] in anchors],
                           inputs={k: v[:2] for k, v in inputs.items()}))
    j.capture("semantic-edits", edits)
    return revised

def dependencies(expr, metrics, visiting=()):
    stack, seen = [expr], set(visiting)
    while stack:
        for name in metric_refs(stack.pop()):
            if name not in seen:
                seen.add(name)
                if name in metrics:
                    stack.append(metrics[name][1])
    return seen


def enforce_axes(expr, axes, metrics, field="categories", *, complete=True):
    """Follow indirect references through derived expressions, not just names in the final IF."""
    if not axes:
        return
    used = dependencies(expr, metrics)
    for test in axes:
        expect(test["avoid"] not in used, field,
               f"原文 {test['ref']} 规定本输出用 {test['use']}，表达式却借用了 {test['avoid']}。请核对所有分支。")
        if complete:
            expect(test["use"] in used, field, f"按 {test['ref']} 核实本输出依赖 {test['use']} 的分支。")


def grouped_text(test, direct):
    group = ",".join(f"{direct[k]!r}:{reference('M', k)}" for k in test["keys"])
    field = direct[test["measure"]]
    query = f"q('$population','sum',{reference('F', field)},match={{{group}}})"
    if test["divisor"] != 1:
        query += " / "+str(test["divisor"])
    return query


def signature(expr):
    return ast.dump(ast.parse(expr, mode="eval").body, include_attributes=False)


def verifies_group(key, metrics, test, direct):
    """Trace the actual expression graph, including separately named sums and averages.

    The calculator compiler supplies defaults for query flags and preserves
    filters. A good subtree cannot mask a second, incompatible use of the measure.
    """
    from .calculation_expression import expression

    total = expression(grouped_text(dict(test, divisor=1), direct))
    field = {"field": direct[test["measure"]]}
    divisor = test["divisor"]
    pending, memo = set(), {}

    def metric(name):
        if name in pending or name not in metrics:
            return "bad"
        if name not in memo:
            pending.add(name)
            memo[name] = trace(expression(metrics[name][1]))
            pending.remove(name)
        return memo[name]

    def trace(node):
        if not isinstance(node, dict):
            return None
        if "ref" in node:
            return metric(node["ref"])
        if node == total:
            return "value" if divisor == 1 else "total"
        if node == field:
            return "bad"
        if "query" in node:
            q = node["query"]
            if q.get("value") == field:
                return "bad"
            return "bad" if any(trace(n) for n in [q.get("value"), q.get("where"), *q["match"].values()]) else None
        op, args = node.get("op"), node.get("args", [])
        kinds = [trace(n) for n in args]
        if not any(kinds):
            return None
        if (op == "div" and kinds == ["total", None] and type(args[1]) is int
                and args[1] == divisor):
            return "value"
        if "bad" in kinds or "total" in kinds:
            return "bad"
        if op == "is_missing":
            return "guard"
        if op in ("lt", "le", "eq", "ne", "ge", "gt", "in") and "value" in kinds:
            return "classification"
        if op in ("if", "and", "or", "not"):
            if "classification" in kinds:
                return "classification"
            if op == "if" and "value" in kinds[1:]:
                return "value"
            return "guard"
        return "bad"

    try:
        return metric(key) in ("classification", "value")
    except (ValueError, RecursionError):
        return False


def scale_edits(tree, test):
    """Only simple comparisons on the cited Excel ratio. Never infer '%' from magnitude."""
    baseline = {decimal(v) for v in test["limits"]}
    raw = {x * 100: x for x in baseline if x}
    changes = []
    observed = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare) or len(node.ops) != 1:
            continue
        pair = (node.left, node.comparators[0])
        for col, val in (pair, pair[::-1]):
            if (isinstance(col, ast.BinOp) and isinstance(col.op, ast.Mult)
                    and isinstance(val, ast.Constant) and type(val.value) in (int, float)
                    and any(reference_name(x, "M") == test["input"] and ast.unparse(y) == "100"
                            for x, y in [(col.left, col.right), (col.right, col.left)])):
                observed.add(Decimal(str(val.value)) / 100)
                continue
            if not (reference_name(col, "M") == test["input"] and
                    isinstance(val, ast.Constant) and type(val.value) in (float, int)):
                continue
            number = Decimal(str(val.value))
            if number in raw and number in baseline:
                raise NeedEvidence(f"原文 {test['ref']} 存在重叠的比例刻度，不能自动选择。")
            if number in raw:
                change = raw[number]
                target = ast.parse(format(change, 'f'), mode="eval").body
                if not isinstance(target, ast.Constant) or Decimal(str(target.value)) != change:
                    raise NeedEvidence("比例小数精度超出可无损转换的范围。")
                val.value = target.value
                changes.append([str(number), str(change)])
                number = change
            observed.add(number)
    return changes, baseline - observed


class Mismatch(TrialFailure):
    """An executable check failed, without a business question or provider failure."""


def constrain(base, tests, primary, save):
    """Implement evidence-backed operations only at their named target. Preserve all other nodes."""
    result = copy.deepcopy(base)
    metrics = result["metrics"]
    direct = direct_fields(primary)
    repairs = []
    for kind in ("units", "groups"):
        for test in tests[kind]:
            key = test["metric"]
            prev = metrics[key][1]
            tree = ast.parse(prev.strip(), mode="eval")
            if kind == "units":
                changes, missing = scale_edits(tree, test)
                if missing:
                    # Equivalent percentage-point or factored expressions need model inspection.
                    raise NeedEvidence(f"{test['ref']} 的 {key} 未直接按原值比较界限 {sorted(map(str,missing))}。")
                if not changes:
                    continue
            else:
                grouping = grouped_text(test, direct)
                measure = reference("M", test["measure"])
                refs = [node for node in ast.walk(tree) if reference_name(node, "M") == test["measure"]]
                if not refs:
                    if not verifies_group(key, metrics, test, direct):
                        raise NeedEvidence(f"{test['ref']} 的 {key} 未落实汇总。应检查分组键和除数，取值应为 {grouping}。")
                    continue
                operands = {x for n in ast.walk(tree) if isinstance(n, ast.Compare)
                            for x in (n.left, *n.comparators)}
                if any(x not in operands for x in refs):
                    raise NeedEvidence(f"{test['ref']} 的 {key} 用了复杂单行算式，请核实 {grouping}。")

                class Replace(ast.NodeTransformer):
                    def visit(self, node):
                        if node in refs:
                            return ast.copy_location(ast.parse(grouping, mode="eval").body, node)
                        return super().visit(node)
                tree = Replace().visit(tree)
                changes = [[measure, grouping]]
            after = ast.unparse(tree)
            if signature(prev) == signature(after):
                raise NeedEvidence(f"{key} 修订没有改变算式。")
            metrics[key][1] = after
            if kind == "groups" and not verifies_group(key, metrics, test, direct):
                raise NeedEvidence(f"{key} 有其他未通过核对的分组或取数条件。")
            repairs.append(dict(kind=kind, metric=key, ref=test["ref"], before=prev, after=after, edits=changes))
    save("semantic-edits", repairs)
    return result


def example_errors(tests, draft, objects):
    """Compare to actual source lines only. No external benchmark is used as Agent feedback."""
    by_row = {}
    for record in objects:
        loc = str(record.get("source", "")).rsplit("!", 1)[-1]
        if loc.isdigit():
            by_row.setdefault(int(loc), []).append(record)
    failures = []
    for sample in tests["examples"]:
        mid, n, expected = sample["metric"], sample["row"], quantity(sample["value"])
        row = by_row.get(n, [])
        col = draft["metrics"].get(mid, [None])[0]
        obs = row[0]["metrics"].get(col) if len(row) == 1 else None
        if obs is None:
            failures.append(dict(ref=sample["ref"], row=n, metric=mid, actual=None,
                                 problem="原文算例未能唯一定位到本行及指标。"))
            continue
        try:
            actual = decimal(obs)
            unit = Decimal(1).scaleb(expected.as_tuple().exponent)
            if mid.startswith("pay_") and draft["metrics"][mid][1].lstrip().startswith("round("):
                unit = Decimal(1).scaleb(-draft["digits"])
            if actual.quantize(unit, rounding=ROUND_HALF_UP) == expected.quantize(unit, rounding=ROUND_HALF_UP):
                continue
        except (InvalidOperation, TypeError, ValueError):
            pass
        failures.append(dict(ref=sample["ref"], row=n, metric=mid, actual=str(obs)[:80],
                             problem="未达到本案原文示例的精度或数值。"))
    return failures


def verify_final_checks(tests, draft, objects):
    """Projection, alternate formulas or fallback repairs must not undo a validated rule."""
    metrics = draft["metrics"]
    missing = {x["metric"] for kind in ("units", "groups") for x in tests[kind]} - metrics.keys()
    if missing:
        raise NeedEvidence(f"最终公式丢失应核验的指标 {sorted(missing)}。")
    # Re-running the transformations on a copy is a test for idempotence.
    changes = []
    try:
        constrain(draft, tests, metrics, lambda _, logs: changes.extend(logs))
        for test in tests["axes"]:
            name = test["output"]
            if name not in metrics:
                raise NeedEvidence(f"缺少团队或奖项的输出 {name}。")
            enforce_axes(metrics[name][1], [test], metrics)
    except (KeyError, ValueError) as exc:
        raise Mismatch([dict(problem=str(exc)[:320])], {"checks": tests}) from exc
    if changes:
        raise Mismatch([dict(problem="最终公式未落实已确认的单位或分组", ref=x["ref"],
                             metric=x["metric"]) for x in changes], changes)
    return example_errors(tests, draft, objects)


def reconcile_objects(receipt, draft, objects):
    """Recompute funding identities independently on the exact retrieved object set."""
    if len(objects) != receipt["checks"]["projects"] or len({x["key"] for x in objects}) != len(objects):
        raise NeedEvidence("核算对象缺失或重复，停止导出。")
    with localcontext() as arithmetic:
        arithmetic.prec = 50
        aggregate = Decimal(0)
        for record in objects:
            try:
                amounts = [Decimal(str(record[k])) for k in ("total", "payable", "alloc", "round_delta")]
                holds = sum((Decimal(str(x)) for x in record["destinations"].values()), Decimal(0))
                gross, payable, amount, tail = amounts
                amount_field = draft["metrics"][draft["amount"].removeprefix("M.")][0]
                displayed = Decimal(str(record["metrics"][amount_field]))
                tolerance = Decimal("1e-16")
                if (not all(x.is_finite() for x in (*amounts, holds, displayed)) or
                        abs(gross - holds - payable) > tolerance or
                        abs(amount - payable - tail) > tolerance or amount != displayed):
                    raise NeedEvidence(f"对象 {record['key']} 的扣减、分配、尾差或公式金额不一致。")
                aggregate += amount
            except (InvalidOperation, KeyError, TypeError) as exc:
                raise NeedEvidence("核算明细缺少可核实的金额字段。") from exc
        quantum = Decimal(1).scaleb(-draft["digits"])
        # The calculator computes ties using exact fractions. Preserve that
        # decision if the raw decimal reconstruction lands on the same tie.
        raw = Decimal(str(receipt["sums"]["alloc"]))
        total = Decimal(str(receipt["total"]))
        if (not raw.is_finite() or not total.is_finite() or
                abs(raw - aggregate) > Decimal("1e-16") or
                abs(total - aggregate) > quantum / 2 + Decimal("1e-16")):
            raise NeedEvidence("逐项可分配金额之和与总额回执不符。")
    return dict(objects=len(objects), total=str(aggregate))
