"""Synthetic equipment maintenance and travel policies, no reference payout files."""
import asyncio
import copy

import pytest

from bonus_agent.calculation_contracts import InvalidReply, validate
from bonus_agent.calculation_director import direct, evidence_index, supervise
from bonus_agent.calculation_feedback import CheckedModel
from bonus_agent.calculation_run import NeedEvidence
from bonus_agent.calculation_semantics import (
    Mismatch, constrain, enforce_axes, example_errors, field_examples, obligations, ratio_inputs,
    reconcile_objects, validate_checks,
)
from bonus_agent.calculation_workflow import Journal, Workflow


def run(coro):
    return asyncio.run(coro)


class Fake:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []

    async def request(self, name, prompt, packet, **opts):
        self.calls.append((name, packet, opts))
        return next(self.responses)


def test_raw_hypotheses_scan_every_row_without_asking_on_absent_cases(tmp_path):
    from bonus_agent.calculation_materials import inventory, inspect_checks
    from bonus_agent.calculation_contracts import validate

    file = tmp_path / "machines.csv"
    file.write_text("batch,line,lead,backup,split,hours\n"
                    "A,west,J,,,2\nA,east,J,K,50%,0\nB,east,Q,Q,,1\n", encoding="utf8")
    inv = inventory([file])
    fields = {name: [i, "number" if name == "hours" else "text"] for i, name in enumerate(
        ["batch", "line", "lead", "backup", "split", "hours"], 1)}
    checks = [dict(table="t", group=["$row"], values=["lead", "backup"], blank=["split"],
                   reason="两个不同操作员却没有份额"),
              dict(table="t", group=["batch"], values=["line"], nonzero=["hours"],
                   reason="一个批次横跨不同产线")]
    b = dict(tables={"t": dict(source="T1", fields=fields)}, primary="t", keys=["batch"], checks=checks)
    validate("bind", b, inv)
    reports = inspect_checks([file], inv, b)
    assert [r["scanned"] for r in reports] == [3, 3]
    assert [r["eligible"] for r in reports] == [2, 2]
    assert not any(r["hits"] for r in reports)
    with file.open("a", encoding="utf8") as stream:
        stream.write("A,east,J,K,,2\n")
    with pytest.raises(NeedEvidence):
        inspect_checks([file], inv, b)
    reports = inspect_checks([file], inventory([file]), b)
    assert [r["hits"] for r in reports] == [1, 1]
    assert "5" in str(reports[0]["examples"]) and "2" in str(reports[1]["examples"])
    filtered = dict(b, checks=[dict(test, equals={"batch": "B"}) for test in checks])
    reports = inspect_checks([file], inventory([file]), filtered)
    assert [r["eligible"] for r in reports] == [1, 1] and not any(r["hits"] for r in reports)
    for broken in (dict(values=["unknown"]), dict(group=[]), dict(unknown=True), dict(nonzero=["lead"])):
        with pytest.raises(InvalidReply):
            validate("bind", dict(b, checks=[dict(checks[0], **broken)]), inv)


def test_checked_bind_blocks_examples_only_after_counting(tmp_path):
    from bonus_agent.calculation_workflow import bind
    from bonus_agent.calculation_materials import inventory

    file = tmp_path / "courses.csv"
    def attempt(line):
        file.write_text("class,subject\n1,A\n2,B\n1," + line + "\n", encoding="utf8")
        inv = dict(inventory([file]), scope={"period": "2040"})
        response = dict(primary="c", keys=["class_id"], tables={"c":dict(source="T1", fields={
            "class_id": [1, "text"], "subject": [2, "text"]})},
            checks=[dict(table="c", group=["class_id"], values=["subject"], reason="同班存在不同科目")])
        journal = Journal(tmp_path / line)
        model = CheckedModel(Fake(response), journal)
        return run(bind(model, inv, {"T1": {}}, journal.capture, files=[file]))

    assert attempt("A")["keys"] == ["class_id"]
    with pytest.raises(NeedEvidence, match="第2行.*第4行"):
        attempt("C")
    assert Journal(tmp_path / "C").read("source-checks")[0]["hits"] == 1


def test_evidence_follows_referenced_columns_with_no_historical_answers():
    from bonus_agent.calculation_director import recall
    memory = dict(pins={"inputs": {
        "R1": dict(source="entry", row=2, text="工厂代号取入库表第七列的工厂，非填报工厂"),
        "R2": dict(source="entry", row=4, text="员工工时从工时登记提取"),
    }, "rates": {"R4": dict(source="policy", row=3, text="满足条件按8%")}})
    packet = dict(bindings=[dict(file="entry", columns={"plant": [7, "text", "工厂"]})])
    assert set(recall("physical_classification", memory, packet)) == {"R1", "R4"}
    assert set(recall("physical_classification", memory, {})) == {"R4"}
    assert "R1" not in recall("physical_classification", memory, dict(packet, clauses={"R1": memory["pins"]["inputs"]["R1"]}))
    assert not recall("physical_classification", {}, packet)



def material():
    inv = dict(scope={"period": "2040"},
               documents={"handbook": "按工厂汇总件数÷4，分成两档\n合格率档位为8%和35%\n"
                                       "航程用启运日，修理用结单日\n例如第7行修理奖金为 11.235 元，合格率11.00%"},
               sheets={"src": dict(name="log.xlsx", sheet="Repair", columns=[
                   [1, "件数", "", 7, ["8"]], [2, "工厂", "", 2, ["X"]],
                   [3, "合格率", "", 2, ["0.11(Excel比例)"]]])})
    binding = dict(primary="log", keys=["$row"], tables={"log": dict(source="src", fields={
        "count": [1, "number"], "site": [2, "id"], "eff": [3, "ratio"]})})
    metrics = {name: [name, f"q('$project','unique',F.{col})", "source"] for name, col in
               [("volume", "count"), ("plant", "site"), ("score", "eff")]}
    computed = {"distance": ["距离", "iff(M.volume >= 8, 'Y', 'N')", "rule"],
                "rank": ["合格率档", "iff(M.score < 8, 1, iff(M.score < 35, 2, 3))", "rule"],
                "unrelated": ["扣款", "iff(M.volume < 8,35,8)", "rule"]}
    checks = dict(groups=[dict(metric="distance", measure="volume", keys=["plant"], divisor=4, ref="R1")],
                  units=[dict(metric="rank", input="score", limits=["8%", "35%"], ref="R2")],
                  axes=[], examples=[dict(row=7, metric="pay_1", ref="R4", value="11.235")])
    return inv, binding, metrics, computed, checks


def test_plan_elects_reread_and_recalls_only_original_lines(tmp_path):
    inv, binding, *_ = material()
    raw = Fake(dict(action="read", pages=["P1"], purpose="read grouping", pins={}),
               dict(action="plan", pages=[], route="general", purpose="repair", pins={"formulas": ["R1"]}),
               dict(metrics={}, proof="none"), dict(metrics={}, proof="none"))
    j = Journal(tmp_path)
    model = CheckedModel(raw, j)
    model.memory = run(direct(model, j, inv, binding, ["general"]))
    assert model.memory["pins"]["formulas"]["R1"]["text"] == "按工厂汇总件数÷4，分成两档"
    assert raw.calls[0][2]["think"]
    assert run(direct(model, j, inv, binding, ["general"])) == model.memory
    assert len(raw.calls) == 2
    run(model.request("line_aggregates", "", dict(fields={}), review=True, maximum=900))
    assert list(raw.calls[-1][1]["case_evidence"]) == ["R1"]
    assert raw.calls[-1][2]["think"] and raw.calls[-1][2]["maximum"] > 900
    assert "case_evidence" not in raw.calls[0][1]


def test_no_invented_evidence_or_unknown_routes():
    a = dict(action="plan", pages=[], route="general", purpose="repair", pins={"formulas": ["R9"]})
    p = dict(routes=["general"], evidence={}, unread={})
    with pytest.raises(InvalidReply):
        validate("agent_plan", a, p)
    with pytest.raises(InvalidReply):
        validate("agent_plan", dict(a, route="bypass"), p)
    with pytest.raises(InvalidReply):
        validate("agent_plan", dict(a, action="read", pages=["P8"]), p)


def test_constraints_repair_grain_and_scale_only_in_approved_metrics(tmp_path):
    inv, b, metrics, derived, checks = material()
    log = Journal(tmp_path)
    model = CheckedModel(Fake(checks), log)
    d = dict(binding=b, inputs=dict(metrics=metrics))
    c = dict(outputs=[dict(name="修理")], metrics=derived)
    tests = run(obligations(model, log, inv, d, c))
    before = dict(metrics={**metrics, **derived})
    original = copy.deepcopy(before)
    repaired = constrain(before, tests, metrics, log.capture)
    assert before == original
    assert repaired["metrics"]["unrelated"] == derived["unrelated"]
    grade = repaired["metrics"]["distance"][1]
    assert "q('$population', 'sum', F.count, match={'site': M.plant}) / 4" in grade
    assert "0.08" in repaired["metrics"]["rank"][1] and "0.35" in repaired["metrics"]["rank"][1]
    assert len(log.read("semantic-edits")) == 2
    assert constrain(repaired, tests, metrics, lambda *a: None) == repaired
    # A new attempt cannot ask the model to withdraw earlier checks.
    assert run(obligations(model, log, inv, d, c)) == checks


def test_generated_references_are_lossless_and_closed():
    import keyword
    from bonus_agent.calculation_expression import expression, metric_refs, reference
    from bonus_agent.calculation_grain import free_fields
    from bonus_agent.calculation_row_rules import project_field
    from bonus_agent.calculation_semantics import direct_fields, ratio_inputs

    assert project_field("order") == "q('$project','unique',F.order)"
    for name in [*keyword.kwlist, "site", "组别", "Ｋ", "3a", "a b", "a') + 2 #", "a-b", "a\nb"]:
        raw = project_field(name)
        assert expression(raw)["query"]["value"] == {"field": name}
        assert expression(reference("M", name), {name: "金额"}) == {"ref": "金额"}
        assert expression(reference("K", name)) == {"key": name}
        assert list(metric_refs(reference("M", name))) == [name]
        rows = {"amount": ["金额", raw, "工单"]}
        assert direct_fields(rows) == {"amount": name}
        assert not free_fields({"metrics": rows})
        assert free_fields(dict(metrics={"x": ["x", reference("F", name)]})) == {"x": [name]}
        sample = [dict(kind="ratio", raw=["6%"])]
        assert ratio_inputs(rows, {"$project": {name: sample}}) == {"amount": sample}
    assert not list(metric_refs("'M.invented'"))
    assert not direct_fields({"x": ["x", "q('$project','unique',field('from'),where=True)"]})
    with pytest.raises(ValueError):
        expression("q('$project','unique',F.del)")


def test_restored_primary_uses_verified_mapping_only_and_reuses_checks(tmp_path):
    from bonus_agent.calculation_author import merge
    from bonus_agent.calculation_expression import expression
    from bonus_agent.calculation_row_rules import executable_inputs, row_inputs
    from bonus_agent.calculation_run import fingerprint
    from bonus_agent.calculation_tariffs import price_rows

    inv, binding, *_ = material()
    inv["documents"] = {"policy": "按厂区和件数确定工单补贴。"}
    inv["sheets"]["rates"] = dict(name="rates.xlsx", sheet="费率", rows=[
        ["工厂", "任务", "补贴", "其他"], ["X", "修理", "3%", "5%"], ["Y", "修理", "4%", "6%"]])
    binding["tables"]["log"]["fields"] = {"del": [1, "number"], "from": [2, "id"]}
    model = Fake(dict(links=[], joins="无"), dict(fields={"class": ["厂区", "from"], "del": ["件数", "del"]},
                                                    metrics={}, where="True"))
    j = Journal(tmp_path)
    data = run(row_inputs(model, inv, binding, [], j.capture))
    assert executable_inputs(data) is data["inputs"]
    fresh = copy.deepcopy(data)
    for k, col in (("class", "from"), ("del", "del")):
        data["inputs"]["metrics"][k][1] = f"q('$project','unique',F.{col})"
    before = copy.deepcopy(data)
    assert executable_inputs(data) == fresh["inputs"]
    wrong = copy.deepcopy(data)
    wrong["inputs"]["metrics"]["del"][2] = "log · from"
    wrong["inputs"]["metrics"]["class"][1] += " + 1"
    assert executable_inputs(wrong) is wrong["inputs"]
    assert data == before
    cfg = dict(metrics={"part": ["组件", "ref('del') * 2", "工单"]}, base="del", tables=["G1"],
               outputs=[dict(name="补贴", axis="厂区")], rounding=dict(when="each", digits=2), evidence="按单")
    tests = dict(groups=[], units=[], axes=[], examples=[])
    class AtRate(Exception):
        pass
    class Saved:
        async def step(self, key, context, func):
            if key == "classified":
                assert context["initial"] == before["inputs"]
                return cfg
            if key == "semantic-checks":
                return tests
            if key == "aggregate-check":
                assert fingerprint(context) == fingerprint([merge(before["inputs"], dict(metrics=cfg["metrics"])), []])
                return dict(metrics={}, proof="不跨单")
            return await func()
        def capture(self, *args):
            pass
        async def request(self, node, spec, task, **opts):
            assert node == "line_rate"
            for k in ("class", "del"):
                assert task["metrics"][k] == fresh["inputs"]["metrics"][k]
                assert expression(task["metrics"][k][1])["query"]["dataset"] == "$project"
            raise AtRate()
    saved = Saved()
    with pytest.raises(AtRate):
        run(price_rows(saved, inv, data, saved, files=[tmp_path / "log.xlsx"]))
    assert data == before


def test_quoted_names_in_group_repairs_and_axis_checks():
    from bonus_agent.calculation_semantics import dependencies, direct_fields, verifies_group
    from bonus_agent.calculation_row_rules import project_field

    source = {"class": ["车间", project_field("from")], "return": ["件数", project_field("yield")]}
    group = dict(metric="rank", keys=["class"], measure="return", divisor=2, ref="R1")
    draft = dict(metrics={**source, "rank": ["档次", "iff(ref('return') >= 10, 1, 2)"]})
    out = constrain(draft, dict(groups=[group], units=[]), source, lambda *_: None)
    assert verifies_group("rank", out["metrics"], group, direct_fields(source))
    assert dependencies("M.rank", out["metrics"]) == {"rank", "class"}
    assert not verifies_group("rank", out["metrics"], dict(group, divisor=3), direct_fields(source))


def test_grouping_proof_through_separate_metrics():
    from bonus_agent.calculation_semantics import direct_fields, verifies_group
    _, _, inputs, _, tests = material()
    test = tests["groups"][0]
    fields = direct_fields(inputs)
    query = "q('$population','sum',F.count,match={'site':M.plant},nulls='error',empty='error')"

    def valid(total=query, avg="M.total / 4", rank="iff(is_missing(M.avg),None,M.avg >= 50)"):
        metrics = dict(inputs, total=["总量", total], avg=["季度均量", avg], rank=["评级", rank])
        return verifies_group("rank", metrics, test, fields)

    assert valid()
    assert valid(rank="iff(M.plant == 'X','A',iff(M.avg >= 30,'B','C'))")
    for bad in [query.replace("'site'", "'workshop'"), query.replace("M.plant", "M.volume"),
                query.replace("nulls='error'", "nulls='ignore'"), query.replace("empty='error'", "empty='zero'"),
                query.replace("$population", "$project"), query.replace("sum", "avg"),
                query[:-1]+",where=F.count>0)", "M.avg"]:
        assert not valid(total=bad)
    for bad in ["M.total/5", "M.total", "M.total/4+1", "M.total/4/2", "M.volume / 4"]:
        assert not valid(avg=bad)
    for bad in ["is_missing(M.avg)", "iff(M.avg > 1, M.volume, 2)", "M.avg * 0 > 5", "M.avg/2 > 5"]:
        assert not valid(rank=bad)


@pytest.mark.parametrize("change", ["no_unit", "bare", "untyped"])
def test_ratio_must_be_grounded_in_both_input_and_policy(change):
    inv, b, inputs, _, checks = material()
    if change == "bare":
        inv["sheets"]["src"]["columns"][2][4] = ["8"]
    if change == "untyped":
        b["tables"]["log"]["fields"]["eff"][1] = "number"
    if change == "no_unit":
        inv["documents"]["handbook"] = inv["documents"]["handbook"].replace("8%", "8")
    samples = field_examples(inv, b)
    p = dict(evidence=evidence_index(inv), derived=["rank"], ratios=ratio_inputs(inputs, {"$project": samples["log"]}))
    with pytest.raises(InvalidReply, match="units"):
        validate_checks(dict(checks, groups=[], examples=[]), p)


def test_reject_wrong_divisor_and_fake_sample():
    inv, b, _, _, tests = material()
    task = dict(evidence=evidence_index(inv), outputs={"pay_1": "修理"}, derived=["distance"],
                metrics={}, direct=["plant", "volume"], example_rows=[7], required_rows=[7])
    tests["units"] = []
    validate_checks(tests, task)
    with pytest.raises(InvalidReply, match="groups"):
        validate_checks(dict(tests, groups=[dict(tests["groups"][0], divisor=2)]), task)
    for example in ([], [dict(tests["examples"][0], value="20")], [dict(tests["examples"][0], row=9)]):
        with pytest.raises(InvalidReply, match="examples"):
            validate_checks(dict(tests, examples=example), task)


def test_no_cross_borrowing_through_intermediates():
    metrics = dict(start=["发车", "1", "dispatch"], end=["结案", "1", "repair"],
                   kind=["区间", "iff(M.start>1, 'A', 'B')", "guide"])
    axes = [dict(ref="R3", use="end", avoid="start")]
    enforce_axes("M.end == 1", axes, metrics)
    with pytest.raises(InvalidReply, match="start"):
        enforce_axes("M.end == 1 or M.kind == 'A'", axes, metrics)
    with pytest.raises(InvalidReply):
        enforce_axes("True", axes, metrics)


def test_example_needs_actual_row_and_exact_rounding_precision():
    *_, tests = material()
    draft = dict(metrics=dict(pay_1=["修理", "round(M.base,2)", "rule"]), digits=2)
    row = dict(source="x/s!7", metrics={"修理": "11.24"})
    assert not example_errors(tests, draft, [row])
    for actual in ([], [row, row], [dict(row, metrics={"修理": "11.23"})]):
        assert example_errors(tests, draft, actual)


def test_receipt_reconciliation_handles_no_holds_and_after_sum():
    objects = [dict(key=str(k), total="0.154", payable="0.154", alloc="0.154", round_delta="0",
                    destinations={}, metrics={"维修": "0.154"}) for k in range(2)]
    draft = dict(amount="M.pay", digits=2, metrics={"pay": ["维修", "M.hours", "rule"]})
    rec = dict(total="0.31", sums=dict(alloc="0.308"), checks=dict(projects=2))
    assert reconcile_objects(rec, draft, objects)["objects"] == 2
    with pytest.raises(NeedEvidence):
        reconcile_objects(dict(rec, total="0.32"), draft, objects)
    with pytest.raises(NeedEvidence):
        reconcile_objects(rec, draft, [objects[0], objects[0]])
    objects[1]["destinations"]["hold"] = "0.01"
    with pytest.raises(NeedEvidence):
        reconcile_objects(rec, draft, objects)


@pytest.mark.parametrize("repeat", [False, True])
def test_local_replan_keeps_other_steps_and_stops_repeated_failures(tmp_path, repeat):
    inv, *_ = material()
    raw = Fake(dict(action="rates", ref="R3", reason="重查日期"))
    host = Workflow(None, raw, tmp_path, [], {})
    host.verify_sources = lambda: {"revision": "a"}
    host.j.put("inventory", inv)
    host.model.memory = dict(route="rows")
    ran = []

    async def tick(key):
        ran.append(key)
        return len(ran)

    async def attempt():
        for key in ("classified", "channel-0"):
            await host.j.step(key, {}, lambda: tick(key))
        if repeat or not host.model.refocus:
            raise Mismatch([dict(ref="R3", actual="1", metric="price")], {"price": "M.hours"})
        return "ok"

    host._calculate = attempt
    if repeat:
        with pytest.raises(NeedEvidence, match="重复"):
            run(supervise(host))
        with pytest.raises(NeedEvidence, match="重复"):
            run(supervise(host))
    else:
        assert run(supervise(host)) == "ok"
        assert run(supervise(host)) == "ok"
    assert ran == ["classified", "channel-0", "channel-0"]
    assert [c[0]for c in raw.calls] == ["course_correct"]


def test_unknown_business_decision_is_not_a_replanning_opportunity(tmp_path):
    agent = Workflow(None, Fake(), tmp_path, [], {})
    agent.verify_sources = lambda: {"revision": "b"}

    async def wait():
        raise NeedEvidence("谁是受益人")
    agent._calculate = wait
    with pytest.raises(NeedEvidence, match="受益人"):
        run(supervise(agent))
    assert not agent.model.model.calls


def test_late_replacement_cannot_discard_the_verified_classification():
    from bonus_agent.calculation_semantics import verify_final_checks
    _, _, inputs, derived, tests = material()
    tests["examples"] = []
    before = dict(metrics={**inputs, **derived})
    revised = constrain(before, tests, inputs, lambda *a: None)
    assert verify_final_checks(tests, revised, []) == []
    with pytest.raises(Mismatch):
        verify_final_checks(tests, before, [])
    # A correctly expressed percentage-point comparison must not be scaled twice.
    revised["metrics"]["rank"][1] = "iff(M.score*100 < 8,1,iff(100*M.score<35,2,3))"
    assert verify_final_checks(tests, revised, []) == []


def test_row_checkpoints_refuse_changed_samples_before_any_export(tmp_path):
    import base64
    import hashlib
    from bonus_agent.calculation_contracts import validate
    rows = [dict(key="line", source="repair!7", metrics={"修理": "11.23"}, total="11.23",
                 payable="11.23", alloc="11.23", round_delta="0", destinations={})]
    draft = dict(metrics=dict(pay_1=["修理", "round(M.base,2)", "guide"]), amount="pay_1", digits=2)
    receipt = dict(result_id="batch", total="11.23", sums=dict(alloc="11.23"), checks=dict(projects=1))
    tests = dict(material()[-1], groups=[], units=[])
    validate("semantic_checks", tests, dict(evidence=evidence_index(material()[0]), outputs={"pay_1":"修理"},
                                           metrics={}, example_rows=[7]))
    class Client:
        exports = 0
        async def call(self, tool, **args):
            assert tool == "bonus_export"
            self.exports += 1
            return dict(result_id=args["result_id"], bytes=3, sha256=hashlib.sha256(b"abc").hexdigest(),
                        content_base64=base64.b64encode(b"abc").decode(), next_offset=None)
    file = tmp_path / "rules.txt"
    file.write_text("guide")
    host = Workflow(Client(), Fake(), tmp_path / "result", [file], {})
    spec = host.verify_sources()
    j = host.j
    async def value(x):
        return x
    host.model.memory = run(j.step("mission", spec, lambda: value({"route": "rows"})))
    run(j.step("semantic-checks", {}, lambda: value(tests)))
    stage = Journal(j.root / "basis")
    result = dict(receipt=receipt, draft=draft, objects=rows)
    with pytest.raises(Mismatch):
        run(host._publish(result))
    assert not j.has("release-check") and not host.client.exports
    rows[0].update(total="11.24", alloc="11.24", payable="11.24", metrics={"修理":"11.24"})
    receipt.update(total="11.24", sums=dict(alloc="11.24"))
    stage.put("basis", receipt)
    stage.put("current", draft)
    run(host._publish(result))
    assert host.client.exports == 1
    host.recall()
    j.put("semantic-checks", dict(tests, examples=[]))
    with pytest.raises(NeedEvidence):
        host.recall()
