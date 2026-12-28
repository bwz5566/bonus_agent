"""A single, source-bound equality decision shared by prompts, formulas and probes."""

from __future__ import annotations

from .calculation_expression import expression
from .calculation_run import NeedEvidence, TrialFailure


def derive_formula(rules, default="M.region"):
    # Always use the original value. An output of one rule is never an input
    # to another unless the policy explicitly defines a second classification.
    result = default
    for rule in reversed(rules):
        field, key = rule["field"], rule["key"]
        op = {"eq": "==", "ne": "!="}[rule["operator"]]
        condition = f"M.{field}=={rule['when_false']!r} and K.{key}{op}{rule['operand']!r}"
        result = f"iff({condition},{rule['when_true']!r},{result})"
    return result


def probes(rules):
    """Inputs only. Do not give the reviewer the result it is meant to predict."""
    cases = {}
    for n, rule in enumerate(rules, 1):
        for suffix, value in (("a", rule["operand"]), ("b", rule["operand"] + "（不同值示例）")):
            cases[f"Q{n}{suffix}"] = dict(rule=n, original=rule["when_false"], value=value)
    return cases


def expected(rule, original, value):
    # Independent truth table, also applied to actual output rows.
    if original != rule["when_false"]:
        return original
    same = value == rule["operand"]
    return rule["when_true"] if same == (rule["operator"] == "eq") else original


def examples(rules):
    for code, sample in probes(rules).items():
        rule = rules[sample["rule"] - 1]
        label = expected(rule, sample["original"], sample["value"])
        yield code, rule, sample, label


def explanation(rule, sample, result):
    relation = "等于" if sample["value"] == rule["operand"] else "不等于"
    return (f"原类别「{sample['original']}」，{rule['label']}{relation}「{rule['operand']}」时，"
            f"应归入「{result}」")


def _interpreter(period, keys):
    from bonus_core.engine.adaptive import CalculationProgram, Dataset, Inputs, validation_program_plan
    population = dict(dataset="probe", keys=keys, where=True, rules=[])
    inputs = Inputs({"probe": Dataset(dict.fromkeys(keys, "text"), ())})
    return CalculationProgram(inputs, validation_program_plan(population), period)


def verify_formula(formula, rules, period):
    """Evaluate the compiled expression with the same interpreter used for actual payouts."""
    from bonus_core.engine.adaptive import Context
    if not rules:
        return
    program = _interpreter(period, sorted({r["key"] for r in rules}))
    tree = expression(formula)
    outside = "（范围外示例）"
    while outside in {r[k] for r in rules for k in ("when_true", "when_false")}:
        outside += "_"
    for _, rule, sample, result in examples(rules):
        for original, wanted in ((sample["original"], result), (outside, outside)):
            ctx = Context(metrics={rule["field"]: original}, keys={rule["key"]: sample["value"]})
            actual = program.eval(tree, ctx)
            if actual != wanted:
                raise NeedEvidence(f"第 {rule['row']} 行的分类算式未通过正反例核对。原类别「{original}」，"
                                   f"{rule['label']}为「{sample['value']}」，应为「{wanted}」，算出「{actual}」。")


def audit_records(draft, rules, objects, *, source="region", output="derived_region"):
    """Check the whole receipt independently, including unchanged and out-of-scope rows."""
    by_source = {r["when_false"]: r for r in rules}
    errors, changed, counts = [], 0, {}
    metrics = draft["metrics"]
    if source not in metrics or output not in metrics:
        raise NeedEvidence("最终结果缺少原始或归类后的类别，无法逐项核验。")
    for row in objects:
        actual = row["metrics"].get(metrics[output][0])
        original = row["metrics"].get(metrics[source][0])
        if not isinstance(original, str) or not original.strip():
            raise NeedEvidence(f"项目 {row['key']} 缺少原始类别，无法核对归属。")
        rule = by_source.get(original)
        wanted = original
        if rule:
            value = row.get("key_values", {}).get(rule["key"])
            if not isinstance(value, str) or not value.strip():
                raise NeedEvidence(f"项目 {row['key']} 缺少{rule['label']}，不能默认归入任一类。")
            wanted = expected(rule, original, value)
            pair = counts.setdefault(original, dict(matched=0, unmatched=0))
            pair["matched" if wanted != original else "unmatched"] += 1
        changed += wanted != original
        if actual != wanted:
            errors.append(dict(key=row["key"], metric=output, original=original, actual=actual,
                               expected=wanted, problem=f"「{original}」应归入「{wanted}」，结果是「{actual}」。"))
    if errors:
        raise TrialFailure(errors, dict(rules=rules, failed=len(errors)), owners=("classify", "formulas"))
    return dict(checked=len(objects), reclassified=changed, unchanged=len(objects) - changed, coverage=counts)


def review_contrasts(draft, period, limit=12, *, computed=False):
    """Illustrate actual comparison semantics. Samples never establish the policy or a payout."""
    import ast
    from decimal import Decimal
    from bonus_core.engine.adaptive import Context

    if not period:
        return {}
    report, program = {}, None
    for metric, (_, source, *_) in draft["metrics"].items():
        node = ast.parse(source.strip(), mode="eval").body
        if isinstance(node, ast.IfExp):
            node = node.test
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "iff" and len(node.args) == 3:
            node = node.args[0]
        if not isinstance(node, ast.Compare) or len(node.ops) != 1:
            continue
        # Preserve original decimal literals, not Python's binary float rendering.
        code = ast.get_source_segment(source.strip(), node)
        if not code or len(code) > 220:
            continue
        tree = expression(f"({code})")
        if tree.get("op") not in ("eq", "ne", "lt", "le", "gt", "ge"):
            continue
        variable, literal = tree["args"]
        # Test the comparison on the result of an expression, without inventing
        # the operand rows or claiming that a synthetic boundary occurred.
        operand = None
        if computed and isinstance(variable, dict) and variable.get("op"):
            operand = ast.get_source_segment(source.strip(), node.left)
            variable = {"ref": "observed"}
            tree = {"op": tree["op"], "args": [variable, literal]}
        if not isinstance(variable, dict) or set(variable) not in ({"ref"}, {"key"}):
            continue
        if isinstance(literal, str) and tree["op"] in ("eq", "ne"):
            values = (literal, literal + "（不同值示例）")
        elif type(literal) is bool and tree["op"] in ("eq", "ne"):
            values = (literal, not literal)
        else:
            sign = 1
            if isinstance(literal, dict) and literal.get("op") == "neg":
                sign, literal = -1, literal["args"][0]
            if type(literal) is int:
                value = Decimal(literal)
            elif isinstance(literal, dict) and set(literal) == {"num"}:
                value = Decimal(literal["num"])
            else:
                continue
            if not value.is_finite() or abs(value.adjusted()) > 24 or len(value.as_tuple().digits) > 24:
                continue
            threshold = value * sign
            step = Decimal(1).scaleb(min(0, value.as_tuple().exponent))
            values = (threshold - step, threshold, threshold + step)
        if program is None:
            program = _interpreter(period, ["sample"])
        field = next(iter(variable.values()))
        cases = []
        for value in values:
            ctx = Context(metrics={field:value}) if "ref" in variable else Context(keys={field:value})
            cases.append(dict(input=str(value) if isinstance(value, Decimal) else value,
                              matched=program.eval(tree, ctx)))
        report[metric] = dict(comparison=code, cases=cases)
        if operand:
            report[metric]["hypothetical_result_of"] = operand
        if len(report) >= limit:
            break
    return report
