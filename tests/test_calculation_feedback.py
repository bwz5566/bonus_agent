"""Real Workflow entry point with no provider or network."""

import asyncio
import json

import pytest

from bonus_agent.calculation_contracts import SCHEMAS, InvalidReply, validate
from bonus_agent.calculation_run import NeedEvidence
from bonus_agent.calculation_session import SessionStop, strict_object, ReplyFormatError
from bonus_agent.calculation_workflow import Workflow


def test_locked_matrix_column_is_derived_after_validation():
    from bonus_agent.calculation_contracts import check_roles
    from bonus_agent.calculation_matrix import lock_columns

    axis = {"field": "night", "true": "晚班", "false": "日班"}
    table = {"rows": [["岗位", "5", "10"]], "columns": ["晚班", "日班"]}
    packet = dict(groups={"A": {"night": "日班"}}, roles=["岗位"], source={"T": table}, fixed_axis=axis)
    answer = dict(tables={"T": dict(unit="percent", roles={"岗位": 1})}, map={"A": {"table": "T"}})
    check_roles(answer, packet)
    locked = lock_columns({"A": {"night": False}}, packet["source"], answer, axis)
    assert locked["map"]["A"]["column"] == 2
    for invalid in (None, 1, True, 3):
        with pytest.raises(InvalidReply):
            check_roles(dict(answer, map={"A": {"table": "T", "column": invalid}}), packet)
    for labels in (["晚班", "晚班"], ["日班", "日班"]):
        with pytest.raises(InvalidReply):
            check_roles(answer, dict(packet, source={"T": dict(table, columns=labels)}))
    with pytest.raises(InvalidReply):
        check_roles(answer, dict(packet, fixed_axis=None))


class Replies:
    def __init__(self, *answers):
        self.answers = iter(answers)
        self.calls = []

    async def request(self, node, instruction, packet, **opts):
        self.calls.append((node, instruction, packet, opts))
        return next(self.answers)


def host(tmp_path, *answers):
    model = Replies(*answers)
    return Workflow(None, model, tmp_path, [], {}), model


def query(h, node, packet):
    return asyncio.run(h.model.request(node, "只完成本步", packet, review=True, maximum=1200))


def dimensions():
    return dict(
        metrics={"zone": ["站点", "iff(M.distance > 1,'远程','近程')", "运输制度第8条"]},
        base="distance",
        tables=["trips"],
        outputs=[dict(name="路程补贴", axis="按站点")],
        rounding={"when": "each", "digits": 2},
        evidence="按单到分",
    )


def trips():
    return dict(
        initial=dict(metrics={"distance": ["里程", "M.km", "行车记录"]}),
        grids={"road": {"header": ["站点", "单价"]}, "rail": {"header": ["车型", "单价"]}},
    )


def test_data_alias_rejected_before_checkpoint_and_only_bad_field_repaired(tmp_path):
    h, provider = host(tmp_path, dimensions(), {"tables": ["road"]})
    packet = trips()

    async def build():
        return await h.model.request("line_dimensions", "只处理维度", packet, review=True)

    result = asyncio.run(h.j.step("classified", packet, build))
    assert result == dict(dimensions(), tables=["road"])
    assert h.j.read("classified") == result
    assert len(provider.calls) == 2
    assert "road" in str(provider.calls[-1][2]) and "rail" in str(provider.calls[-1][2])
    assert "tables" in str(provider.calls[-1][2])
    assert packet == trips()
    assert asyncio.run(h.j.step("classified", packet, build)) == result
    assert len(provider.calls) == 2


def test_boolean_string_does_not_pass_project_check(tmp_path):
    h, provider = host(tmp_path, {"supported": "false", "proof": "边界有冲突"}, {"supported": False})
    assert query(h, "project_contract", {}) == {"supported": False, "proof": "边界有冲突"}
    assert len(provider.calls) == 2


def test_do_not_retry_a_real_business_question(tmp_path):
    h, provider = host(tmp_path, {"question": "班次表第3行无等级，按哪一档？"})
    with pytest.raises(NeedEvidence, match="班次表第3行"):
        query(h, "line_dimensions", trips())
    assert len(provider.calls) == 1


def samples():
    """Minimal valid packets by protocol, independent of any actual customer or award."""
    desc = ["工时", "q('$project','sum',F.qty)", "排班明细第2列"]
    metrics = {"hours": desc}
    cols = {"qty": [2, "number"]}
    table = {"source": "east", "fields": cols}
    inp = {"sheets": {"east": {"columns": [[2, "工时"]]}}}
    binding = {"primary": "jobs", "keys": ["$row"], "tables": {"jobs": table}}
    cases = {}

    def add(nodes, reply, packet=None):
        for key in nodes.split():
            cases[key] = (reply, packet or {})

    add("bind coverage", binding, inp)
    add("bind_fix", {"tables": {"jobs": table}}, dict(inp, **binding))
    names = ["budget_group", "budget_account", "reserve", "arrears", "freeze", "profit", "origin", "roster"]
    add(
        "choose_sources",
        dict(primary=["rows"], evidence="各表用途", **{n: n for n in names}),
        {"input": {n: {} for n in names + ["rows"]}},
    )
    align = dict(
        align={"units": {"kind": "number", "original": ["qty", "qty"]}}, unused=[], evidence="相同列"
    )
    add("align_tables", align, {"candidates": [{"columns": cols}] * 2})
    add("align_only_candidates", align, {"options": [cols] * 2})
    add("align_choice", dict(choices=["0"], proof="一致"), dict(groups={"0": ["量", "量"]}))
    add("source_metrics grouped_inputs", dict(where="F.qty > 0", metrics=metrics))
    add("missing_inputs input_review revise grouped_metrics", dict(metrics=metrics))
    add("columns", dict(metrics=metrics), dict(metrics={}))
    add("verify_relations", dict(metrics=metrics, proof="来源存在"), dict(sources=metrics))
    add("line_aggregates line_grouping", dict(metrics={}, proof="无跨组求和"))
    add("join_check", dict(metrics=metrics), metrics)
    add(
        "ladders",
        dict(
            schedules={"X": dict(method="whole", negative="zero", source="计件奖", steps=[[0, 0.03, True]])}
        ),
    )
    add(
        "compute_metrics",
        dict(metrics={"reward": ["计件奖", "M.hours * 3", "每小时3元"]}, amount="reward", digits=2),
        dict(existing=dict(metrics=metrics)),
    )
    add(
        "lookup_columns",
        dict(links={"part": {"qty": "K.unit"}}, proof="同一单位"),
        dict(indicators={"part": {"columns": cols}}, targets={"K.unit": 1}, date_differences={}),
    )
    add("bind_rates", {"map": {"X": 2}}, {"X": {"columns": [{"id": 2}]}})
    add("project_contract", dict(supported=True, proof="已确认的制度范围"))
    add("review_probe", dict(reason="按工时计算",view="objects",
        tests=[dict(ref="R1",quote="每小时两元",when="True",actual="M.pay",expected="M.hours*2")]),
        dict(fields={"objects":{"hours":"工时","pay":"奖励"}},evidence={"R1":{"text":"每小时两元"}}))
    add(
        "physical_classification",
        dict(
            categories={"zone": ["first", "low"]},
            coefficients=dict(region="a", customer="b", reserve="c", arrears="d"),
            proof="核对分类",
        ),
        dict(
            categories={"zone": 1},
            tariffs={"first": 1},
            margins={"low": 1},
            coefficients=dict.fromkeys("abcd"),
        ),
    )
    links = dict(
        main="jobs",
        initial_bindings={"jobs": [table], "prices": [dict(source="west")]},
        proven_links=[dict(primary="east", other="west", verified_one_to_one=[1])],
    )
    add("line_keys", dict(links=[dict(primary="jobs", other="prices", index=1)], joins="明细关联"), links)
    add(
        "line_inputs",
        dict(where="F.qty > 0", fields={"n": ["数量", "qty"]}, metrics={}),
        dict(main="jobs", initial_bindings={"jobs": [dict(columns=cols)]}),
    )
    add("line_dimensions", dict(dimensions(), tables=["rail"]), trips())
    add(
        "line_rate",
        dict(columns={"day": 2}, categories={"x": "M.paid"}, bands={"day": {"8": "True"}}, proof="制度列2"),
        dict(
            columns={"day": dict(allowed_columns={"2": "元"})},
            choices={"x": dict(table="day", bands={"8": []})},
        ),
    )
    add("line_axes", dict(categories={"x": "M.paid"}), dict(choice_labels={"x": "在职"}))
    add("supplemental_rates", dict(assignments={"X1":dict(rate_id="U1",why="用户明确夜班")},proof="夜班"),
        dict(slots={"X1":{}},rates={"U1":"2%"}))
    add("exception_scope", dict(outputs=["plan"], proof="原件第5条"), dict(outputs={"plan": "差旅费"}))
    add(
        "unlisted_combination",
        dict(predicate="M.active", quote="暂不计奖", proof="原文"),
        dict(evidence=[dict(answer="暂不计奖")]),
    )
    add(
        "obligation_classification obligation_funding obligation_fallback", dict(patch={}, checked="核对完毕")
    )
    add("endpoints", dict(end="hours", metrics={}, proof="按小时"), dict(columns=metrics))
    add("layout", dict(metrics={}, columns={"时间": "M.hours"}, sheets=["单据"]), dict(metrics=metrics))
    add("layout_refs check_layout", dict(metrics={}, mapping={"时间": "M.hours"}), dict(existing=metrics))
    add("report_layout",dict(mode="declared",ref="R1",quote="每类列示"),
        dict(evidence={"R1":{"text":"预留款每类列示一行"}}))
    add("subtotal_types", dict(balances={"hours": True}, evidence="小计"), dict(candidates=metrics))
    add("role_rates", dict(rates={"岗位": "1"}, proof="全额归本人"))
    add("role_dimensions", dict(dimensions=["region"], why="分区"), dict(dimensions={"region": []}))
    add(
        "axis_meaning",
        {"field": "paid", "reason": "按在职", "true": "是", "false": "否"},
        dict(fields={"paid": True}, headers=[["是", "否"]]),
    )
    add(
        "axis_counterexample",
        dict(field="paid", proof="反例", columns={"是": True, "否": False}),
        dict(fields={"paid": True}, required_columns=["是", "否"]),
    )
    add(
        "role_cells",
        dict(
            tables={"A": dict(unit="percent", roles={"岗位": 1})},
            map={"day": dict(table="A", column=1)},
            proof="日班",
        ),
        dict(groups={"day": {}}, roles=["岗位"], source={"A": dict(rows=[[]], columns=["日班"])}),
    )
    add(
        "allocation",
        dict(
            members={
                "岗位": dict(
                    kind="columns", dataset="team", match={"team": "K.group"}, pairs=[{"name": "person"}]
                )
            },
            rounding=dict(when="after_sum", digits=2),
        ),
        dict(
            roles=["岗位"],
            key_fields=["group"],
            available_tables={"team": ["名册", {"team": "班组", "person": "姓名"}]},
        ),
    )
    add(
        "independent_basis independent_allocation final_verdict_basis final_verdict_allocation",
        dict(version="trial", verdict="pass", evidence=["时段", "单价", "工时"], issues=[]),
        dict(version="trial"),
    )
    add(
        "adjudicate_basis adjudicate_allocation",
        dict(action="保留现有算式", evidence="明细", quote="按照工时"),
        dict(facts=["按照工时计奖"], actual_expressions=[], schedules=[]),
    )
    add("agent_plan",dict(action="plan", route="general", purpose="按单核算", pins={}, pages=[]),
        dict(routes=["general"], evidence={}, unread={}))
    add("semantic_checks",dict(units=[], groups=[], axes=[], examples=[]), {})
    add("course_correct",dict(action="inputs", ref="R1", reason="核查日期"),
        dict(actions=["inputs"],evidence={"R1":"日期"}))
    add("evaluate_options", dict(action="select", option="A", refs=["R1"], reason="逐行", pages=[]),
        dict(eligible=["A"], evidence={"R1":"原始明细"}, required=[], unread={}))
    return cases


@pytest.mark.parametrize("node", sorted(SCHEMAS))
def test_every_registered_node_rejects_incorrect_shape_recovers_and_rechecks(tmp_path, node):
    reply, packet = samples()[node]
    h, provider = host(tmp_path, ["invalid"], reply)
    assert query(h, node, packet) == reply
    assert len(provider.calls) == 2
    assert provider.calls[0][3] == provider.calls[1][3]
    assert provider.calls[0][0] == provider.calls[1][0] == node
    assert "correction" in provider.calls[-1][2]
    record = json.loads(next(tmp_path.glob("validation-*.json")).read_bytes())
    assert record["status"] == "corrected" and len(record["rejections"]) == 1
    validate(node, reply, packet)


def test_contract_is_mandatory_at_all_model_call_sites():
    import ast
    from pathlib import Path
    from bonus_agent.calculation_obligations import evidence

    operations = set()
    for path in (Path(__file__).resolve().parents[1] / "bonus_agent").glob("calculation_*.py"):
        for call in ast.walk(ast.parse(path.read_text("utf-8"))):
            if not (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr == "request"
            ):
                continue
            node = call.args[0]
            if isinstance(node, ast.Constant):
                operations.add(node.value)
            else:
                assert isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add)
                prefix = ast.literal_eval(node.left)
                stages = (
                    evidence(dict(documents={}, sheets={}))
                    if prefix == "obligation_"
                    else ["basis", "allocation"]
                )
                operations.update(prefix + stage for stage in stages)
    assert set(samples()) == operations == set(SCHEMAS)


@pytest.mark.parametrize(
    "node,key,value",
    [
        ("line_keys", "links", [{"primary": "jobs", "other": "prices", "index": False}]),
        ("line_keys", "links", [{"primary": "jobs", "other": "prices", "index": 2}]),
        ("line_inputs", "fields", {"n": ["数量", "unknown"]}),
        ("line_dimensions", "tables", ["rail", "rail"]),
        ("line_dimensions", "base", "invented"),
        ("line_dimensions", "rounding", {"digits": True, "when": "each"}),
        ("line_rate", "columns", {"day": 1}),
        ("line_rate", "bands", {"day": {"1": "True"}}),
        ("line_rate", "categories", {"invented": "False"}),
        ("align_choice", "choices", ["-1"]),
        ("allocation", "members", {"岗位": {"kind": "columns", "dataset": "missing"}}),
        ("allocation", "rounding", {"when": "each", "digits": 2}),
        ("line_dimensions", "rounding", {"when": "per_record", "digits": 2}),
        ("role_cells", "map", {"day": {"table": "A", "column": 22}}),
        ("role_dimensions", "dimensions", ["age"]),
        ("bind", "tables", {"jobs": {"source": "east", "fields": {"qty": [20, "number"]}}}),
        ("bind_rates", "map", {"X": True}),
        ("lookup_columns", "links", {"part": {"total": "K.unit"}}),
        ("source_metrics", "metrics", {"x": ["标题", "__import__('os')", "无"]}),
        ("compute_metrics", "digits", True),
        ("compute_metrics", "metrics", {"reward": ["补贴", "M.not_found", "上游未定义"]}),
        (
            "compute_metrics",
            "metrics",
            {"reward": ["补贴", "M.temp", "循环"], "temp": ["基数", "M.reward", "循环"]},
        ),
        ("exception_scope", "outputs", ["late"]),
        ("axis_counterexample", "columns", {"是": "False", "否": True}),
        ("subtotal_types", "balances", {"hours": "true"}),
        (
            "ladders",
            "schedules",
            {
                "t": dict(
                    method="whole", source="单价", negative="zero", steps=[[3, 0.4, True], [2, 0.5, True]]
                )
            },
        ),
    ],
)
def test_selective_repair_keeps_valid_fields(tmp_path, node, key, value):
    expected, packet = samples()[node]
    h, model = host(tmp_path, {**expected, key: value}, {key: expected[key]})
    assert query(h, node, packet) == expected
    assert model.calls[1][2]["correction"]["field"] == key


def test_never_replace_other_fields_or_resend_same_error_after_restart(tmp_path):
    h, model = host(tmp_path, dimensions(), {"tables": ["road"], "base": "zone"}, {"tables": ["rail"]})
    result = query(h, "line_dimensions", trips())
    assert len(model.calls) == 3 and result == dict(dimensions(), tables=["rail"])
    h, model = host(tmp_path, dimensions(), dict(dimensions(), evidence="换句话说"))
    with pytest.raises(NeedEvidence, match="相同"):
        query(h, "line_dimensions", trips())
    assert len(model.calls) == 2
    h, model = host(tmp_path, dict(dimensions(), tables=["rail"]))
    with pytest.raises(NeedEvidence, match="停止反复"):
        query(h, "line_dimensions", trips())
    assert not model.calls
    changed = dict(trips(), scope={"answer": "按月统计"})
    assert query(h, "line_dimensions", changed)["tables"] == ["rail"]


def test_incorrect_prior_output_revoked_before_reuse(tmp_path):
    from bonus_agent.calculation_run import fingerprint

    h, model = host(tmp_path, dimensions(), {"tables": ["rail"]})
    h.j.put("classified", dimensions())
    h.j.put("classified-checkpoint", dict(input=fingerprint(trips()), output=fingerprint(dimensions())))

    async def run():
        return await h.model.request("line_dimensions", "本步", trips())

    result = asyncio.run(h.j.step("classified", trips(), run))
    assert len(model.calls) == 2 and result["tables"] == ["rail"]
    assert h.j.read("classified") == result
    assert len(list(tmp_path.glob("classified-previous-*.json"))) == 1


def test_version_mismatch_needs_full_review_and_real_objections_are_never_rewritten(tmp_path):
    node = "independent_basis"
    valid, packet = samples()[node]
    h, m = host(tmp_path, dict(valid, version="old"), valid)
    assert query(h, node, packet) == valid
    assert "重新独立核对" in m.calls[1][1]
    h, m = host(tmp_path, dict(valid, issues=["名单原件相互冲突"]), valid)
    with pytest.raises(NeedEvidence, match="名单原件"):
        query(h, node, packet)
    assert len(m.calls) == 1
    negative = dict(valid, verdict="revise", issues=["工时3.5小时与明细不符"])
    h, m = host(tmp_path, negative, valid)
    assert query(h, node, packet) == negative and len(m.calls) == 1


def test_unknown_stage_or_duplicate_and_unsettled_billing_fail_closed(tmp_path):
    h, m = host(tmp_path, {})
    with pytest.raises(NeedEvidence, match="未登记|缺少输出校验"):
        query(h, "new_node", {})
    assert not m.calls
    for value in ('{"a":1,"a":0}', '{"nested":{"a":2,"a":3}}', '{"v":NaN}'):
        with pytest.raises(ReplyFormatError):
            strict_object(value)

    class Uncertain:
        calls = 0

        async def request(self, *args, **kw):
            self.calls += 1
            raise SessionStop("用量未知")

    raw = Uncertain()
    h = Workflow(None, raw, tmp_path, [], {})
    with pytest.raises(SessionStop):
        query(h, "bind", {})
    assert raw.calls == 1


def test_unvalidated_response_does_not_advance_checkpoint(tmp_path):
    h, m = host(tmp_path, dimensions(), dimensions())

    async def broken():
        return await h.model.request("line_dimensions", "本步", trips())

    with pytest.raises(NeedEvidence, match="相同"):
        asyncio.run(h.j.step("classified", trips(), broken))
    assert not h.j.has("classified") and not h.j.has("classified-checkpoint")


@pytest.mark.parametrize("mode", ["ok", "limited", "unknown", "stop"])
def test_fresh_gateway_bills_every_repair_once_and_never_resends_unknown_cost(tmp_path, monkeypatch, mode):
    from types import SimpleNamespace
    import httpx
    from bonus_agent.calculation_session import Meter, DeepSeekSession

    calls = []
    events = []

    async def send(_client, url, **kwargs):
        body = json.loads(kwargs["content"])
        assert body["model"] == "pro" and body["max_tokens"] == 1200
        calls.append(body["messages"])
        if mode == "unknown" and len(calls) == 2:
            raise httpx.ReadTimeout("no receipt")
        if len(calls) == 1:
            content = json.dumps(dimensions())
        else:
            assert "correction" in json.loads(calls[-1][-1]["content"])
            content = '{"tables":["road"]}'
        return httpx.Response(
            200,
            json=dict(
                id=str(len(calls)),
                usage=dict(prompt_tokens=20, completion_tokens=12, total_tokens=32),
                choices=[dict(message=dict(content=content), finish_reason="stop")],
            ),
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", send)
    ai = object.__new__(DeepSeekSession)
    ai.meter = Meter(tmp_path / "usage.sqlite", 8500 if mode == "limited" else 50000)
    ai.models = [None, SimpleNamespace(model="pro", api_key="unused")]
    ai.run = "current"
    ai.stop = lambda: mode == "stop" and bool(calls)
    ai.on_tick = lambda **x: events.append(x)
    agent = Workflow(None, ai, tmp_path, [], {})
    if mode == "limited":
        # Count the actual reserved envelope for the first request and exhaust
        # the remaining capacity before the next send.
        old = ai.meter.finish

        def settle(*args, **kw):
            usage = args[1]
            usage["total_tokens"] = 8200
            return old(*args, **kw)

        monkeypatch.setattr(ai.meter, "finish", settle)
    if mode == "ok":
        assert query(agent, "line_dimensions", trips()) == dict(dimensions(), tables=["road"])
        assert len(calls) == 2 and ai.meter.summary() == dict(calls=2, used=64, reserved=0)
    else:
        with pytest.raises(SessionStop):
            query(agent, "line_dimensions", trips())
        assert len(calls) == (2 if mode == "unknown" else 1)
        assert (ai.meter.summary()["reserved"] > 0) == (mode == "unknown")
    assert sum(e["event"] == "output_correction" for e in events) == 1


def test_review_checkpoint_is_bound_to_verified_plan(tmp_path):
    h, _ = host(tmp_path)
    rec = dict(result_id="id")
    ctx = [rec, {"formula": "M.hours"}, {}]

    async def reviewed():
        return {"result_id": "id", "status": "agent_reviewed"}

    asyncio.run(h.j.step("verified", ctx, reviewed))
    assert h.j.checked("verified", ctx)["result_id"] == "id"
    with pytest.raises(NeedEvidence):
        h.j.checked("verified", [rec, {"formula": "M.charge"}, {}])
    h.j.put("verified", dict(result_id="changed"))
    with pytest.raises(NeedEvidence):
        h.j.checked("verified", ctx)


@pytest.mark.parametrize(
    "bad", ['{"x":1,"x":2}', '{"x":NaN}', '{"x":1e999}', '{"a":{"b":0,"b":1}}', '{"ok":true}{"error":true}']
)
def test_common_json_reader_rejects_conflicting_decisions(bad):
    from bonus_agent.llm import LLMError, parse_json

    with pytest.raises(LLMError):
        parse_json(bad)


def test_light_client_can_restore_reply_without_recalculating():
    from bonus_agent.calculation_agent import CalculationAgent

    tools = []
    answers = []
    reviews = []

    class Client:
        async def call(self, tool, **kw):
            tools.append(tool)
            if tool == "bonus_capabilities":
                return dict(protocol="bonus-calculator/1")
            if tool == "bonus_calculate":
                return dict(status="calculated", stage="basis", result_id="current")
            assert tool == "bonus_read"
            return dict(result_id="current", items=[{"hours": 2}])

    async def author(prompt, packet):
        answers.append(packet)
        return [] if len(answers) == 1 else {"plan": {"tables": {}}}

    async def reviewer(prompt, packet):
        reviews.append(packet)
        return (
            {} if len(reviews) == 1 else dict(verdict="pass", result_id="current", evidence="按登记工时核实")
        )

    async def approve_retry(card):
        return dict(issue_id=card["issue_id"],action="accept")
    result = asyncio.run(CalculationAgent(Client(), author, reviewer, ask_user=approve_retry).basis("工时"))
    assert result["status"] == "agent_reviewed"
    assert "correction" in answers[-1] and "correction" in reviews[-1]
    assert tools.count("bonus_calculate") == 1


@pytest.mark.parametrize(
    "rule", [{"when": "none"}, {"when": "per_record", "digits": 3}, {"when": "after_sum", "digits": 0}]
)
def test_personnel_rounding_uses_its_own_contract(rule):
    a, p = samples()["allocation"]
    validate("allocation", dict(a, rounding=rule), p)


def test_columns_cannot_change_funding_or_discard_inputs():
    a, p = samples()["columns"]
    with pytest.raises(InvalidReply):
        validate("columns", dict(a, amount="another"), p)
    with pytest.raises(InvalidReply):
        validate("columns", dict(a, drop=["hours"]), p)


@pytest.mark.parametrize("node", sorted(SCHEMAS))
def test_corrupt_required_fields_cannot_reach_workflow(node):
    good, packet = samples()[node]
    for field, kind in SCHEMAS[node].items():
        for malformed in (None, [], "", {}, True, 1):
            if type(malformed) is kind and malformed != "":
                continue
            with pytest.raises(InvalidReply):
                validate(node, dict(good, **{field: malformed}), packet)


def test_check_formulas_are_named_and_cannot_use_invalid_syntax():
    good, packet = samples()["compute_metrics"]
    validate("compute_metrics", dict(good, checks={"sign": ["M.reward>=0", "核对符号"]}), packet)
    for wrong in ([1], {"key": []}, {"key": ["untrusted()", "说明"]}):
        with pytest.raises(InvalidReply):
            validate("compute_metrics", dict(good, checks=wrong), packet)


def test_loop_is_bounded_when_proposed_values_keep_changing(tmp_path):
    h, provider = host(tmp_path, dimensions(), {"tables": ["nonexistent"]}, {"tables": ["no_grid"]})
    with pytest.raises(NeedEvidence, match="次数已用完"):
        query(h, "line_dimensions", trips())
    assert len(provider.calls) == 3 and not h.j.has("classified-checkpoint")


def test_old_spoken_answer_and_notes_are_not_replayed_as_new_instructions(tmp_path):
    h, provider = host(tmp_path, dimensions(), {"tables": ["rail"]})
    packet = dict(
        trips(),
        scope={"answer": "本批使用轨道运输"},
        initial=dict(trips()["initial"], irrelevant="无关旧单据"),
    )
    query(h, "line_dimensions", packet)
    correction = provider.calls[-1]
    assert "无关旧单据" not in str(correction)
    assert "本批使用轨道运输" in str(correction[2])
    assert "本批使用轨道运输" not in correction[1]
    record = next(tmp_path.glob("validation-*.json")).read_text("utf8")
    assert "无关旧单据" not in record and "本批使用轨道运输" not in record
