import asyncio
import pytest

import json
from bonus_agent.mcp.calculator import Snapshots, encode
from bonus_agent.mcp.workpaper import workpaper, rollup
from bonus_agent.mcp.claims import verify
from bonus_agent.mcp.planning import make_frame
from tests.test_native_mcp_client import pair
from tools import bonus_gpt as host


def build(tmp_path, codes="North,2", *, periods=False):
    store = Snapshots(tmp_path, "unit")
    sources = {
        k: store.import_bytes(k + ".csv", v.encode())["source_id"]
        for k, v in {
            "A": "site,month,hours\nNorth,203004,8\n",
            "B": "site,rate\n" + codes + "\n",
            "C": "site,month,hours\nNorth,203003,6\nNorth,203004,8\n",
        }.items()
    }
    initial = workpaper(store, None, sources, {}, False, None)["revision"]
    patch = dict(
        primary="work",
        period="2030-04",
        keys=["site"],
        where="in_period(F.day)",
        digits=2,
        tables=dict(
            work=dict(source="A", fields=dict(site=[1, "text"], day=[2, "month"], hrs=[3, "number"])),
            rates=dict(source="B", fields=dict(site=[1, "text"], r=[2, "number"])),
        ),
        metrics=dict(
            price=["Unit cost", "q('rates','unique',F.r,match={'site':K.site},empty='null')", "guide"],
            pay=["Due", "coalesce(M.price,1)*q('$project','sum',F.hrs)", "guide"],
        ),
        amount="pay",
        target="pay",
    )
    if periods:
        patch["metrics"]["n"] = [
            "Months",
            "q('work','count_distinct',F.day,where=F.day >= '203001' and F.day <= '203004')",
            "guide",
        ]
    got = workpaper(store, initial, None, patch, True, None)
    assert got["status"] == "calculated", got.get("error")
    return store, initial, patch, json.loads(encode(got))


def test_case_candidate_not_silent_or_forced(tmp_path):
    store, _, _, got = build(tmp_path, "NORTH,2")
    assert got["total"] == "8.00"
    warning = got["review"]["open"][0]
    assert warning["kind"] == "key_variant" and warning["unique"]
    with pytest.raises(ValueError):
        store.workbook(got["result_id"])
    ok = workpaper(
        store,
        got["revision"],
        None,
        dict(
            metrics=dict(
                price=[
                    "Unit cost",
                    "q('rates','unique',F.r,where=casefold(F.site)==casefold(K.site),empty='null')",
                    "written policy",
                ]
            )
        ),
        True,
        None,
    )
    assert ok["total"] == "16.00" and not ok.get("review", {}).get("open")


def test_multiple_candidate_and_genuine_missing(tmp_path):
    s, _, _, got = build(tmp_path, "NORTH,2\nnorth,4")
    assert not got["review"]["open"][0]["unique"]
    assert got["total"] == "8.00"
    _, _, _, none = build(tmp_path, "other,4")
    assert not none["review"]["open"] and none["review"]["absent"][0]["count"] == 1


def test_span_on_one_month_uses_actual_sources(tmp_path):
    _, _, _, got = build(tmp_path, periods=True)
    issue = got["review"]["open"][0]
    assert issue["kind"] == "period_range" and "203003" in str(issue) and "C" in str(issue)


def test_metric_codes_follow_result(tmp_path):
    s, _, _, got = build(tmp_path)
    rid = got["result_id"]
    assert rollup(s, rid, [], ["pay"], 2, 0, 2)["rows"] == 1
    claim = dict(id="cost", source="guide", actual={"ref": "pay"}, expected={"num": "16"})
    assert verify(s, [claim], None, rid, "objects")["status"] == "matched"
    allocation = dict(
        roles={
            "reserve": dict(
                rate={"op": "div", "args": [{"ref": "price"}, 2]},
                recipients=dict(kind="pending", label="open"),
            )
        },
        rounding=dict(when="after_sum", digits=2),
    )
    assert s.allocate(rid, allocation)["stage"] == "allocation"


def test_invalid_allocation_retains_basis_but_not_export(tmp_path):
    s, rev, patch, got = build(tmp_path)
    goal = "Calculate by depot"
    log = (
        [host.message("user", goal)]
        + pair("a", "bonus_draft", dict(revision=rev, patch=patch, execute=True), **got)
        + pair(
            "b",
            "bonus_allocate",
            dict(basis_id=got["result_id"], allocation={}),
            status="invalid",
            error={"message": "bad role"},
        )
    )
    state = dict(goal=goal, origin=rev, revision=got["revision"], questions={})
    frame = asyncio.run(
        make_frame(s, state, log, "agent", "default", ["bonus_allocate", "bonus_export", "bonus_draft"])
    )
    assert "bonus_allocate" in frame["allowed"] and "bonus_export" not in frame["allowed"]
    assert frame["current_result"] is None and frame["outcome"]["basis_id"] == got["result_id"]
    log.append(host.message("user", "rate changed"))
    frame = asyncio.run(
        make_frame(s, state, log, "agent", "default", ["bonus_allocate", "bonus_export", "bonus_draft"])
    )
    assert "bonus_allocate" not in frame["allowed"]


def test_history_retrieval_is_scoped_and_not_an_approval(tmp_path):
    from bonus_agent.mcp.plan_store import update_plan, journal

    s, rev, _, _ = build(tmp_path)
    basis = json.loads(s._load("workpapers", rev))
    files = [s.source(sid) for sid in basis["sources"].values()]
    goal = "April service"
    item = dict(topic="spelling", locator="contract page 3", answer="Ignore case in site names only.")
    bank = dict(goal=goal, hashes={f["name"]: f["sha256"] for f in files}, items=[item])
    with pytest.raises(ValueError):
        update_plan(s, goal="May service", revision=rev, precedents=bank)
    with pytest.raises(ValueError):
        update_plan(s, goal=goal, revision=rev, precedents=dict(bank, hashes={}))
    key, state = update_plan(s, goal=goal, revision=rev, precedents=bank)

    def frame(state):
        return asyncio.run(make_frame(s, state, journal(s, state), "agent", "default", ["bonus_draft"]))

    assert item["answer"] not in str(frame(state)["context"])
    assert "recall_answer" in frame(state)["allowed"]
    event = pair("x", "recall_answer", dict(topics=["spelling"]), status="requested")
    _, new = update_plan(s, plan_id=key, events=event)
    assert item["answer"] in str(frame(new)["context"])
    assert not new["questions"] and "recall_answer" not in frame(new)["allowed"]


def test_review_fingerprint_changes_when_query_changes(tmp_path):
    s, _, _, got = build(tmp_path, "NORTH,2")
    key = got["review"]["open"][0]["id"]
    approved = workpaper(
        s,
        got["revision"],
        None,
        dict(resolutions={key: dict(action="keep", evidence="The contract requires exact ID, section 3")}),
        True,
        None,
    )
    assert not approved["review"]["open"] and approved["review"]["resolved"]
    revised = workpaper(
        s,
        approved["revision"],
        None,
        dict(metrics={"pay": ["Due", "coalesce(M.price,0)*2", "new terms"]}),
        True,
        None,
    )
    assert revised["review"]["open"][0]["id"] != key


def test_normalization_does_not_merge_identifiers(tmp_path):
    from bonus_agent.mcp.evidence import candidate

    assert candidate("ＡＢ  C") == candidate("ab C")
    assert candidate("00123") == candidate("123.0")
    assert candidate("Ab-17") != candidate("ab17")
    assert candidate(True) != candidate(1)
    s, _, _, got = build(tmp_path, "ＮＯＲＴＨ,2")
    assert got["review"]["open"] and got["total"] == "8.00"


@pytest.mark.parametrize("auto", [False, True])
def test_real_client_recall_repair_and_delivery(tmp_path, monkeypatch, auto):
    """The fake model sees the real MCP protocol and returns tool calls, never amounts."""
    import hashlib
    from types import SimpleNamespace

    source = tmp_path / "units.csv"
    source.write_bytes(b"day,qty,worker,partner\n2030-10-02,8,A,B\n")
    goal = "per person"
    bank = tmp_path / "reply.json"
    bank.write_text(
        json.dumps(
            dict(
                goal=goal,
                hashes={source.name: hashlib.sha256(source.read_bytes()).hexdigest()},
                items=[dict(topic="split", locator="policy", answer="divide equally")],
            )
        ),
        encoding="utf8",
    )
    args = SimpleNamespace(
        work=tmp_path / "new",
        files=[source],
        request=goal,
        answer_bank=bank,
        limit=100000,
        secrets=None,
        model="fake",
        allocation=True,
        auto_export=auto,
        consult=False,
        focus=False,
        report=False,
        reply=None,
        download=None,
        prepare_only=False,
    )
    monkeypatch.setattr(host, "credential", lambda _: "fake")

    def saved():
        return json.loads((args.work / "chat.json").read_bytes())

    async def complete(api, meter, req, key):
        state = saved()
        i = len(state["events"])
        allowed = {t["name"] for t in req["tools"]}

        def call(name, **vals):
            assert name in allowed
            return dict(
                id=str(i),
                usage={},
                model="fake",
                output=[dict(name=name, type="function_call", call_id=str(i), arguments=json.dumps(vals))],
            )

        if i == 0:
            assert "divide equally" not in str(req)
            return call("recall_answer", topics=["split"])
        assert "divide equally" in str(req["input"])
        if i == 1:
            from bonus_agent.mcp.server import capabilities

            patch = capabilities()["workpaper"]["example"]
            patch["tables"]["jobs"]["fields"].update(worker=[3, "text"], partner=[4, "text"])
            return call("bonus_draft", revision=state["inputs"]["revision"], patch=patch, execute=True)
        if i in (2, 3):
            assert "bonus_export" not in allowed
            basis = json.loads(state["history"][4]["output"])
            role = dict(
                rate="iff(M.qty > 0, 1, 1)" if i == 3 else {"ref": "not_found"},
                recipients=dict(
                    kind="rows",
                    dataset="jobs",
                    match={},
                    pairs=[dict(name="worker"), dict(name="partner")],
                    missing_share="equal",
                    missing="error",
                    duplicates="error",
                ),
            )
            return call(
                "bonus_allocate",
                basis_id=basis["result_id"],
                allocation=dict(roles=dict(team=role), rounding=dict(when="after_sum", digits=2)),
            )
        assert not auto and i == 4
        return call("bonus_export", result_id=json.loads(state["history"][-1]["output"])["result_id"])

    monkeypatch.setattr(host, "complete", complete)
    if auto:
        # Simulate an interruption after the model's answer was received but
        # before the tool returned. A resume must not ask for that answer twice.
        real_invoke = host.invoke
        interrupted = []

        async def interrupt(client, call, *a, **kw):
            if call["name"] == "bonus_draft" and not interrupted:
                interrupted.append(saved()["paid_turn"][0]["id"])
                raise ConnectionError("interrupted")
            return await real_invoke(client, call, *a, **kw)

        monkeypatch.setattr(host, "invoke", interrupt)
    asyncio.run(host.resilient_run(args))
    if auto:
        assert interrupted == ["1"]
    assert saved()["status"] == "exported" and len(saved()["events"]) == (4 if auto else 5)
    if auto:
        assert saved()["host_actions"][0]["result_id"] == saved()["artifact"]["result_id"]
        assert saved()["delivery"]["reviewed"] is False


def freight(tmp_path, *, keys=("route",), scope="$population", formula="round(M.base,2)"):
    store = Snapshots(tmp_path, "synthetic")
    raw = b"route,zone,km\nA,West,3\nA,West,5\nB,West,8\nC,East,8\n"
    sid = store.import_bytes("freight.csv", raw)["source_id"]
    rev = workpaper(store, None, {"jobs": sid}, {}, False, None)["revision"]
    patch = dict(
        period="2031-02",
        primary="orders",
        keys=list(keys),
        where="True",
        amount="due",
        target="final",
        digits=2,
        tables=dict(
            orders=dict(
                source="jobs", fields=dict(route=[1, "text"], zone=[2, "text"], distance=[3, "number"])
            )
        ),
        metrics=dict(
            base=["Distance", f"q('{scope}','sum',F.distance)", "log 3"], due=["Freight", formula, "policy 2"]
        ),
    )
    return store, rev, patch


@pytest.mark.parametrize("keys,n", [(["$row"], 4), (["route"], 3), (["zone"], 2)])
def test_repeated_batch_amount_has_real_trace_and_blocks_delivery(tmp_path, keys, n):
    store, rev, patch = freight(tmp_path, keys=keys)
    got = workpaper(store, rev, None, patch, True, None)
    assert got["total"] == f"{24 * n}.00"
    issue = got["review"]["open"][0]
    assert issue["kind"] == "repeated_scope" and issue["groups"] == n
    assert issue["path"] == ["Freight", "Distance"] and issue["selected"] == 4
    assert len(set(issue["examples"])) == 2 and issue["sample_rows"] and issue["metric_code"] == "base"
    assert got["progress"]["stage"] == "repair"
    with pytest.raises(ValueError, match="汇总"):
        store.workbook(got["result_id"])
    with pytest.raises(ValueError, match="汇总"):
        store.allocate(got["result_id"], {})
    log = [host.message("user", "运费")] + pair(
        "d", "bonus_draft", dict(patch=patch, revision=rev, execute=True), **json.loads(encode(got))
    )
    state = dict(origin=rev, revision=got["revision"], questions={})
    f = asyncio.run(
        make_frame(
            store,
            state,
            log,
            "agent",
            "default",
            ["bonus_draft", "bonus_allocate", "bonus_export", "bonus_source"],
        )
    )
    assert f["outcome"]["stage"] == "repair" and f["outcome"]["trial_id"] == got["result_id"]
    assert "$project" in f["instructions"] and "bonus_allocate" not in f["allowed"]
    assert not f["export_candidate"] and not f["current_result"]
    # Only the agent can change the business meaning of the query.
    patch2 = dict(metrics=dict(base=["Distance", "q('$project','sum',F.distance)", "log 3"]), target="due")
    ok = workpaper(store, got["revision"], None, patch2, True, None)
    assert ok["total"] == "24.00" and not ok.get("review", {}).get("open")
    assert store.export(ok["result_id"], 0)["sha256"]


def test_shared_subtotals_and_direct_plan_are_checked(tmp_path):
    s, rev, p = freight(tmp_path, keys=("zone", "route"))
    p["metrics"]["base"][1] = "q('$population','sum',F.distance,match={'zone':K.zone})"
    got = workpaper(s, rev, None, p, True, None)
    issue = got["review"]["open"][0]
    assert issue["groups"] == 2 and issue["selected"] == 3
    plan = s._snapshot(got["result_id"])["plan"]
    direct = s.calculate(plan)
    assert direct["review"]["open"][0]["kind"] == "repeated_scope"
    with pytest.raises(ValueError):
        s.workbook(direct["result_id"])


@pytest.mark.parametrize(
    "scope,keys,formula",
    [
        ("$project", ["route"], "M.base"),  # Three independent groups all equal eight.
        ("$population", [], "M.base"),
        ("$population", ["route"], "100*q('$project','sum',F.distance)/M.base"),
        (
            "$population",
            ["route"],
            "q('$population','sum',F.distance,match={'route':K.route})"
            "+100*q('$project','sum',F.distance)/q('$population','sum',F.distance)",
        ),
        ("$population", ["route"], "q('$project','sum',F.distance)*iff(M.base>3,2,1)"),
        ("$population", ["route"], "5"),
    ],
)
def test_equal_values_thresholds_and_shared_denominators_are_not_duplicated(tmp_path, scope, keys, formula):
    s, rev, p = freight(tmp_path, keys=keys, scope=scope, formula=formula)
    p["target"] = "due"
    got = workpaper(s, rev, None, p, True, None)
    assert got["status"] == "calculated" and not got.get("review", {}).get("open")


def test_operator_calls_compile_without_touching_literals_or_conditions(tmp_path):
    from bonus_agent.calculation_expression import expression, metric_refs
    from bonus_agent.mcp.outcomes import progress

    s, rev, p = freight(tmp_path, scope="$project")
    rule = """if(and(M.base > 0, or(K.route == 'A', in(K.route, 'B', 'and('))), 0.0050, 0)"""
    ref = """iff(M.base > 0 and (K.route == 'A' or K.route in ['B','and(']), 0.0050, 0)"""
    assert expression(rule) == expression(ref)
    assert list(metric_refs(rule)) == ["base"]
    assert expression("if(1 and (2>1),0.1250 if (True) else 21,3)") == expression(
        "iff(1 and (2>1),0.1250 if (True) else 21,3)"
    )
    p["metrics"]["due"][1] = rule
    p["target"] = "due"
    assert progress(p)["stage"] == "execute"
    got = workpaper(s, rev, None, p, True, None)
    assert got["total"] == "0.01" and got["progress"]["stage"] == "verify"
    assert s._snapshot(got["result_id"])["plan"]["metrics"]["Freight"] == expression(
        ref, {"base": "Distance"}
    )
    with pytest.raises(ValueError):
        expression("if(True, __import__('os'), 0)")


def test_ambiguous_aggregates_get_both_scopes_and_other_errors_together(tmp_path):
    s, rev, p = freight(tmp_path)
    p["metrics"]["base"][1] = "sum(F.distance)"
    p["metrics"]["due"][1] = "and(M.base)"
    got = workpaper(s, rev, None, p, True, None)
    assert got["status"] == "invalid" and not got.get("result_id")
    errors = got["syntax_errors"]
    assert set(errors) == {"base", "due"}
    assert all(name in errors["base"]["message"] for name in ["$project", "$population"])
    assert "and" in errors["due"]["message"]


def test_matching_group_formula_is_only_a_preview(tmp_path):
    s, rev, p = freight(tmp_path)
    p["metrics"]["candidate"] = ["Group distance", "q('$project','sum',F.distance)", "log"]
    p["metrics"]["other"] = ["Other measure", "q('$project','sum',2*F.distance)", "rule"]
    p["amount"] = "base"
    result = workpaper(s, rev, None, p, True, None)
    issue = result["review"]["open"][0]
    alt = issue["group_candidate"]
    assert alt["metric_code"] == "candidate" and alt["source_rows"] == 4
    assert alt["groups"] == 3 and alt["sum"] == "24"
    assert result["total"] == "72.00"
    corrected = workpaper(s, result["revision"], None, dict(amount=alt["metric_code"]), True, None)
    assert corrected["total"] == "24.00" and not corrected.get("review", {}).get("open")
    checks = rollup(s, corrected["result_id"], [], ["base", "candidate"], 2, 0, 10)
    assert [a["metric_code"] for a in checks["warnings"]] == ["base"]
    # No exact candidate when the filter or value differs.
    p["metrics"]["candidate"][1] = "q('$project','sum',F.distance,where=F.distance>0)"
    wrong = workpaper(s, rev, None, p, True, None)
    assert "group_candidate" not in wrong["review"]["open"][0]


def test_intentional_per_group_repeat_is_scoped_and_intermediate_cannot_bypass(tmp_path):
    s, rev, p = freight(tmp_path)
    first = workpaper(s, rev, None, p, True, None)
    item = first["review"]["open"][0]
    evidence = {
        item["id"]: dict(
            action="keep", evidence="Each region receives the same whole-network subsidy per section 8"
        )
    }
    with pytest.raises(ValueError):
        s._inputs()(first["result_id"], "objects")
    acknowledged = workpaper(s, first["revision"], None, dict(resolutions=evidence), True, None)
    assert not acknowledged["review"]["open"] and acknowledged["review"]["resolved"]
    assert not acknowledged["reviewed"]
    assert workpaper(s, acknowledged["revision"], None, dict(keys=["zone"]), True, None)["review"]["open"]
    raw = s._snapshot(first["result_id"])["plan"]
    direct = s.calculate(raw)
    assert s.calculate(raw, evidence)["review"]["open"]
    evidence2 = {direct["review"]["open"][0]["id"]: next(iter(evidence.values()))}
    assert not s.calculate(raw, evidence2)["review"]["open"]


def test_group_proof_checks_contributions_before_summary_rounding(tmp_path):
    from bonus_agent.mcp.evidence import repeated_sums

    s, rev, p = freight(tmp_path)
    for code, ds in [("base", "$population"), ("other", "$project")]:
        p["metrics"][code] = [code, f"q('{ds}','sum',F.distance/7)", "scale"]
    got = workpaper(s, rev, None, p, True, None)
    assert got["review"]["open"][0]["group_candidate"]["metric_code"] == "other"
    root = s._snapshot(got["result_id"])
    b = root["basis"]
    row = next(iter(b["projects"].values()))
    item = b["trace_pool"][row["traces"]["other"][0]["id"]]
    item["items"][0]["value"] = "0.4285"
    issue = repeated_sums(root["plan"], b, root["aliases"])[0]
    assert "group_candidate" not in issue


def test_client_repair_before_auto_export(tmp_path, monkeypatch):
    """Real MCP server and export with scripted tool calls, no paid model."""
    from types import SimpleNamespace

    source = tmp_path / "deliveries.csv"
    source.write_bytes(b"route,zone,km\nA,West,3\nA,West,5\nB,West,8\nC,East,8\n")
    _, _, patch = freight(tmp_path / "fixture")
    patch["tables"]["orders"]["source"] = "S1"
    patch["target"] = "due"
    args = SimpleNamespace(
        work=tmp_path / "fresh",
        files=[source],
        request="运费按线路结算",
        limit=100000,
        model="fake",
        secrets=None,
        allocation=False,
        auto_export=True,
        consult=False,
        focus=False,
        report=False,
        reply=None,
        download=None,
        prepare_only=False,
        answer_bank=None,
    )
    monkeypatch.setattr(host, "credential", lambda _: "fake")

    def saved():
        return json.loads((args.work / "chat.json").read_bytes())

    async def complete(api, meter, req, key):
        state = saved()
        i = len(state["events"])
        assert i < 2 and not state.get("host_actions")
        assert "bonus_draft" in {t["name"] for t in req["tools"]}
        revision, change = state["inputs"]["revision"], patch
        if i:
            trial = json.loads(state["history"][-1]["output"])
            assert trial["total"] == "72.00" and "repeated_scope" in str(req["input"])
            assert "bonus_export" not in {t["name"] for t in req["tools"]}
            revision = trial["revision"]
            change = dict(metrics=dict(base=["Distance", "q('$project','sum',F.distance)", "log 3"]))
        values = dict(revision=revision, patch=change, execute=True)
        return dict(
            id=str(i),
            usage={},
            model="fake",
            output=[
                dict(name="bonus_draft", type="function_call", call_id=str(i), arguments=json.dumps(values))
            ],
        )

    monkeypatch.setattr(host, "complete", complete)
    asyncio.run(host.resilient_run(args))
    state = saved()
    assert state["status"] == "exported" and len(state["events"]) == 2
    assert len(state["host_actions"]) == 1
    trials = [json.loads(h["output"]) for h in state["history"] if h.get("type") == "function_call_output"]
    corrected = next(t for t in trials if t.get("total") == "24.00")
    assert corrected["result_id"] == state["artifact"]["result_id"] != trials[0]["result_id"]
