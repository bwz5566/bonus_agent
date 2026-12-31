"""Read-only counterexamples on an actual plan or a content-addressed result."""

from decimal import Decimal, localcontext
from fractions import Fraction

from bonus_core.calculator.program import compute, distribute, _guard
from bonus_core.calculator.tables import require
from bonus_core.engine.adaptive import Context, OPERATORS, _decimal, _native, _number

from .calculator import digest, encode

VIEWS = {
    "records": ("project", "role", "person_id", "role_rate", "share", "raw", "destination", "alloc"),
    "people": ("id", "raw", "amount", "destination"),
}
OPS = frozenset("add sub mul div neg abs min max round eq ne lt le gt ge and or not if is_missing".split())


def problem(stage, message, *, location=None, impact=None, subject=None):
    """A presentation contract for any chat host. No session or approval on the server."""
    card = dict(
        stage=stage,
        problem=message,
        location=location,
        impact=impact,
        subject=subject,
        requires_confirmation=True,
        question="请确认按核对建议处理，还是补充说明或更正材料？也可以暂停。",
        choices=["核对建议后处理", "补充或更正", "暂停"],
    )
    return dict(card, issue_id=digest(encode(card)))


def references(node, fields, depth=0):
    require(depth <= 16, "核对条件过深。")
    if isinstance(node, (bool, str)) or type(node) is int:
        return set()
    require(isinstance(node, dict), "核对项只能用指标、原文常量或算术表达式。")
    if set(node) == {"ref"}:
        value = node["ref"]
        require(isinstance(value, str) and value in fields, f"核对项引用了不存在的指标 {value}。")
        return {value}
    if set(node) == {"num"}:
        require(isinstance(node["num"], str), '核对式的 num 值必须带引号，例如 {"num":"0.05"}。整数也可直接写 1。')
        return set()
    require(
        set(node) == {"op", "args"} and isinstance(node["op"], str) and node["op"] in OPS,
        "核对项只能使用公布的比较、逻辑和算术运算。",
    )
    lo, hi = OPERATORS[node["op"]]
    args = node["args"]
    require(type(args) is list and lo <= len(args) <= (hi or 32), "核对项的参数个数错误。")
    return set().union(*(references(a, fields, depth + 1) for a in args))


def validate_claims(claims, fields):
    require(type(claims) is list and 1 <= len(claims) <= 12, "每次核对 1 到 12 项。")
    require(len(encode(claims)) <= 24000, "请拆分核对条件。")
    _guard(claims)
    names = set()
    for c in claims:
        require(
            isinstance(c, dict)
            and set(c)
            in ({"id", "source", "actual", "expected"}, {"id", "source", "actual", "expected", "when"}),
            "每项需要 id、source、actual、expected，可选 when。",
        )
        require(
            all(isinstance(c[x], str) and 0 < len(c[x].strip()) <= 320 for x in ("id", "source"))
            and c["id"] not in names,
            "核对项须有唯一编号和原文出处。",
        )
        names.add(c["id"])
        references(c.get("when", True), fields)
        actual = references(c["actual"], fields)
        expected = references(c["expected"], fields)
        require(actual and c["actual"] != c["expected"], "必须对比实际指标和独立推导的关系。")
        if isinstance(c["actual"], dict) and "ref" in c["actual"]:
            require(not actual.intersection(expected), "预期值不能用待核对指标自己推导。")


def display(v):
    return _decimal(v) if _number(v) else v


def examine(program, rows, c):
    count = failures = missing = 0
    first = difference = unknown = None
    for key, ctx in rows:

        def evaluate(expr):
            return program.eval(expr, ctx, exact=True)

        test = evaluate(c.get("when", True))
        require(type(test) is bool, f"{c['id']} 的适用条件应返回真或假。")
        if not test:
            continue
        count += 1
        a, b = evaluate(c["actual"]), evaluate(c["expected"])
        example = dict(key=key, actual=display(a), expected=display(b))
        if a is None or b is None:
            missing += 1
            unknown = unknown or example
            continue
        numeric = _number(a) and _number(b)
        if numeric:
            example["delta"] = display(a - b)
        if not ((numeric or type(a) is type(b)) and a == b):
            failures += 1
            difference = difference or example
        first = first or example
    status = "counterexample" if failures else "not_covered" if missing or not count else "matched"
    return dict(
        id=c["id"],
        source=c["source"],
        status=status,
        tested=count,
        mismatched=failures,
        missing=missing,
        example=difference or unknown or first,
    )


def verify(store, claims, plan, result_id, view):
    """Recompute without saving anything, including when the proposed plan is wrong."""
    require((plan is None) != (result_id is None), "请只提供 plan 或 result_id 其中之一。")
    if view == "population":
        from bonus_core.calculator.membership import Selection
        require(claims == [], "范围取证只接受空 claims，不能代替金额核对。")
        if result_id is not None:
            state, root = store._plan_pair(result_id)
            plan = root["plan"]
        selection = Selection(plan, store._inputs())
        if result_id is not None:
            selection.check_saved(root["basis"])
            require(selection.program.population == root["summary"]["effective_population"],
                    "本版实际筛选条件已变化。")
        return dict(selection.proof, result_id=result_id)
    require(view in ("objects", *VIEWS), "只能核对对象、分配明细或人员。")
    if result_id is not None:
        state, root = store._plan_pair(result_id)
        plan = root["plan"]
    require(
        view == "objects" or (result_id is not None and "allocation" in state),
        "核对人员或分配明细需要分配版本。",
    )
    fields = plan["metrics"] if view == "objects" else VIEWS[view]
    if result_id is not None and view == "objects":
        from .evidence import resolve_refs
        claims = resolve_refs(root, claims)
    validate_claims(claims, fields)
    fetch = store._inputs()
    with localcontext() as ctx:
        ctx.prec = 48
        program, basis = compute(plan, fetch)
        if result_id is not None:
            require(encode(basis) == encode(root["basis"]), "重新计算与指定版本的原始对象不一致。")
        if view == "objects":
            # The engine kept the exact rational context for each actual object.
            rows = [(k, pair[1]) for k, pair in program._contexts.items()]
        else:
            allocation = distribute(program, basis, state["allocation"], fetch)
            data = allocation["rows" if view == "records" else "people"]
            saved = state["settlement"]["rows" if view == "records" else "people"]
            require(len(data) == len(saved), "本版人员或分配明细数量发生变化。")
            rows = []
            for pos, (r, old) in enumerate(zip(data, saved)):
                scalars = {}
                for k in VIEWS[view]:
                    if k == "alloc":
                        scalars[k] = program._contexts[r["project"]][1].metrics[plan["amount"]]
                        continue
                    v = r[k]
                    require(v == (Decimal(old[k]) if _number(v) else old[k]), "分配明细复算与本版不符。")
                    scalars[k] = _native(v, True)
                if "exact_raw" in r:
                    scalars["raw"] = Fraction(*r["exact_raw"])
                label = [pos + 1, r.get("project"), r.get("person_id", r.get("id"))]
                rows.append((label, Context(metrics=scalars)))
        reports = [examine(program, rows, c) for c in claims]
    bad = next((r for r in reports if r["status"] == "counterexample"), None)
    gap = next((r for r in reports if r["status"] == "not_covered"), None)
    issue = bad or gap
    ans = dict(
        result_id=result_id,
        plan_digest=digest(encode(plan)),
        claims_digest=digest(encode(claims)),
        view=view,
        objects=len(rows),
        reports=reports,
        reviewed=False,
        status=issue["status"] if issue else "matched",
    )
    if issue:
        ans["interaction"] = problem(
            "check",
            "发现实际值与预期不同。" if bad else "没有适用记录，或有记录缺值，不能确认。",
            location=issue["source"],
            impact=issue,
            subject=[result_id, ans["plan_digest"], ans["claims_digest"]],
        )
    return ans
