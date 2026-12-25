"""Public MCP + host issue handshake, including declined and replayed decisions."""

import asyncio
import base64

import pytest

from tests.test_calculator_protocol import calc
from bonus_agent.calculation_cli import conversation
from bonus_agent.calculation_dialog import WaitingForUser
from bonus_agent.calculation_contracts import InvalidReply, validate
from bonus_agent.calculation_project import verify_parameters
from bonus_agent.calculation_run import NeedEvidence

run = asyncio.run


class Actor:
    def __init__(self, *answers):
        self.answers = iter(answers)
        self.calls = []
        self.events = []

    async def request(self, node, prompt, packet, **options):
        self.calls.append((node, packet))
        return next(self.answers)

    def on_tick(self, **event):
        self.events.append(event)


class Calls:
    def __init__(self, calc):
        self.calc = calc
        self.calls = []

    async def call(self, name, **params):
        self.calls.append(name)
        return self.calc.call(name, **params)


def test_public_check_does_not_persist_or_approve_a_plan(calc, tmp_path):
    cap = calc.call("bonus_capabilities")
    plan = cap["example"]
    claim = cap["claim_check"]["example"]
    assert not list(tmp_path.rglob("results"))
    assert calc.call("bonus_check_claims", plan=plan, claims=[claim])["status"] == "matched"
    assert not list(tmp_path.rglob("results"))
    receipt = calc.call("bonus_calculate", plan=plan)
    key = receipt["result_id"]
    disputed = dict(claim, expected=26)
    result = calc.call("bonus_check_claims", result_id=key, claims=[disputed])
    assert result["interaction"]["requires_confirmation"] is True
    assert result["status"] == "counterexample" and not result["reviewed"]
    assert result["reports"][0]["example"]["delta"] == "2"
    assert result["result_id"] == key
    assert calc.call("bonus_read", result_id=key) == receipt
    assert calc.call("bonus_check_claims", result_id=key, plan=plan, claims=[claim])["status"] == "invalid"
    other = calc.call("bonus_check_claims", result_id=key, claims=[dict(claim, when=False)])
    assert other["status"] == "not_covered" and other["reports"][0]["tested"] == 0
    assert other["interaction"]["issue_id"] != result["interaction"]["issue_id"]


def test_real_allocation_and_person_rows_cannot_get_confused_with_basis(calc):
    cap = calc.call("bonus_capabilities")
    key = calc.call("bonus_calculate", plan=cap["example"])["result_id"]
    allocated = calc.call("bonus_allocate", basis_id=key, allocation=cap["allocation_example"])
    for view, actual, expected in [("people", "amount", "raw"), ("records", "raw", "alloc")]:
        claim = dict(id="unit", source="规则二", actual={"ref": actual}, expected={"ref": expected})
        bad = calc.call("bonus_check_claims", result_id=key, view=view, claims=[claim])
        assert bad["status"] == "invalid" and bad["interaction"]["requires_confirmation"]
        ok = calc.call("bonus_check_claims", result_id=allocated["result_id"], view=view, claims=[claim])
        assert ok["status"] == "matched" and ok["reports"][0]["tested"] == 1


@pytest.mark.parametrize(
    "bad",
    [
        {"ref": "bogus"},
        {"ref": "amount"},
        {"op": "mul", "args": [1, {"ref": "amount"}]},
        {"op": "import", "args": []},
        {"query": {}},
        {"ref": "units", "x": 1},
    ],
)
def test_question_cannot_use_unknown_tools_or_circular_proof(calc, bad):
    cap = calc.call("bonus_capabilities")
    claim = dict(cap["claim_check"]["example"], expected=bad)
    result = calc.call("bonus_check_claims", plan=cap["example"], claims=[claim])
    assert result["status"] == "invalid"


def test_offsetting_errors_do_not_hide_under_equal_totals(calc):
    cap = calc.call("bonus_capabilities")
    plan = cap["example"]
    plan["tables"]["t"]["rows"].append({"unit": "B", "score": "6"})
    claim = dict(cap["claim_check"]["example"], expected={"num": "24.5"})
    chk = calc.call("bonus_check_claims", plan=plan, claims=[claim])
    assert chk["reports"][0]["tested"] == chk["reports"][0]["mismatched"] == 2
    assert chk["status"] == "counterexample"


def scenario(tmp_path, calc, monkeypatch, *, price=2, when="True"):
    # A different domain. A heading gives a total; detail rows explain the split.
    file = tmp_path / "guide.txt"
    policy = "有效工时每小时两元，白班和夜班相加。"
    file.write_text(policy, encoding="utf8")
    scope = {"period": "2030Q4"}
    source = {"name": "time.csv", "sheet": "CSV", "rows": [["day", "night"], ["2", "3"], ["4", "0"]]}
    inv = dict(scope=scope, documents={file.name: policy}, sheets={"log": source})
    monkeypatch.setattr("bonus_agent.calculation_project.layout_source", lambda _: ("log", source["rows"]))
    b = dict(
        primary="work",
        keys=["$row"],
        coverage="按行",
        tables=dict(work=dict(source="log", fields=dict(day=[1, "number"], night=[2, "number"]))),
    )
    d = dict(
        where="True",
        digits=2,
        amount="pay",
        metrics=dict(
            day=["白班", "q('$project','sum',F.day)", "表"],
            night=["夜班", "q('$project','sum',F.night)", "表"],
            pay=["奖金", "M.day*2 + M.night*2", policy],
        ),
    )
    proposal = dict(
        view="objects",
        reason="核对两班合计",
        tests=[
            dict(
                ref="R1",
                quote="有效工时每小时两元",
                actual="M.pay",
                expected=f"(M.day + M.night)*{price}",
                when=when,
            )
        ],
    )
    actor = Actor(
        dict(supported=False, proof="怀疑只计白班"),
        proposal,
        dict(action="保留现有算式", evidence="夜班另计再加总，原式同时包含两项", quote="M.night*2"),
    )
    client = Calls(calc)
    args = (client, actor, tmp_path / "host", [file], scope, [])
    host = conversation(*args)
    file_data = base64.b64encode(b"day,night\n2,3\n4,0\n").decode()
    snapshot = calc.call("bonus_import", name="time.csv", content_base64=file_data)
    host.j.put("sources", {"log": {"source_id": snapshot["source_id"], "sheet": "CSV"}})

    def check(h):
        return run(verify_parameters(h.model, inv, b, {}, d, h.j))

    return args, host, check


def test_agent_challenges_a_false_veto_then_waits_for_user_and_resumes(tmp_path, calc, monkeypatch):
    args, host, verify = scenario(tmp_path, calc, monkeypatch)
    with pytest.raises(WaitingForUser) as err:
        verify(host)
    card = err.value.card
    assert card["details"]["comparisons"][0]["tested"] == 2
    assert card["details"]["sources"][0]["row"] == 1
    assert all(
        s in card["message"] for s in ("guide.txt", "实测", "适用 2 条", "实际值", "原审核意见", "复判")
    )
    contract = args[1].calls[0][1]
    assert "白班" in str(contract["clauses"]) and "暂扣" not in str(contract)
    assert "accept" in card["choices"]
    client, actor = args[:2]
    assert [x[0] for x in actor.calls] == ["project_contract", "review_probe", "adjudicate_basis"]
    assert actor.events[0]["event"] == "issue_detected" and actor.events[-1]["event"] == "awaiting_user"
    assert client.calls == ["bonus_check_claims"]
    with pytest.raises(WaitingForUser):
        conversation(*args)
    with pytest.raises(NeedEvidence):
        conversation(*args, issue="wrong", choice="accept")
    with pytest.raises(WaitingForUser):
        conversation(*args, issue=card["issue_id"], choice="pause")
    resumed = conversation(*args, issue=card["issue_id"], choice="accept")
    result = verify(resumed)
    assert result["resolution"] == "user_confirmed_recheck"
    assert result["original"]["supported"] is False
    assert len(actor.calls) == 3 and len(client.calls) == 1
    assert not host.j.has("local-confirmation") and not host.j.has("awaiting-confirmation")
    with pytest.raises(NeedEvidence):
        conversation(*args, issue=card["issue_id"], choice="accept")


@pytest.mark.parametrize(
    "price,when,status", [(3, "True", "counterexample"), (2, "M.day>99", "not_covered")]
)
def test_counterexample_and_missing_coverage_cannot_be_overridden(
    tmp_path, calc, monkeypatch, price, when, status
):
    args, host, verify = scenario(tmp_path, calc, monkeypatch, price=price, when=when)
    with pytest.raises(WaitingForUser) as err:
        verify(host)
    card = err.value.card
    assert "accept" not in card["choices"]
    assert card["details"]["comparisons"][0]["status"] == status
    assert len(args[1].calls) == 2
    with pytest.raises(NeedEvidence):
        conversation(*args, issue=card["issue_id"], choice="accept")
    revision = conversation(*args, issue=card["issue_id"], choice="amend", note="按验收工时")
    assert "按验收工时" in revision.scope["answer"]
    assert revision.j.root != host.j.root and not revision.j.has("sources")
    assert conversation(*args).j.root == revision.j.root
    assert host.j.has("interaction") and not revision.j.has("local-confirmation")
    args[3][0].write_text("changed")
    with pytest.raises(NeedEvidence):
        conversation(*args)


def test_review_probes_must_cite_supplied_text_and_reject_unknown_aliases():
    packet = dict(fields=dict(objects={"hours": "工时"}), evidence={"R1": {"text": "每小时一元"}})
    for q, e in [("错误的引文", "2"), ("每小时一元", "M.fake"), ("每小时一元", "M.hours")]:
        reply = dict(
            view="objects",
            reason="测试",
            tests=[dict(ref="R1", quote=q, when="True", actual="M.hours", expected=e)],
        )
        with pytest.raises(InvalidReply):
            validate("review_probe", reply, packet)


def test_chat_agent_verifies_reviewer_rechecks_after_reply_without_new_calculation(calc):
    from bonus_agent.calculation_agent import CalculationAgent

    cap = calc.call("bonus_capabilities")
    client = Calls(calc)
    notice = []

    async def author(_, packet):
        return dict(plan=cap["example"])

    async def notify(card):
        notice.append((card, client.calls[-1]))

    async def reviewer(_, packet):
        key = packet["result"]["result_id"]
        if "countercheck" in packet:
            assert packet["countercheck"]["challenge"]["status"] == "matched"
            return dict(verdict="pass", result_id=key, evidence="同一条原始记录复核为28")
        return dict(
            verdict="revise",
            result_id=key,
            evidence="单价3.5",
            reason="单价是否漏乘",
            observation=packet["observations"][0]["observation"],
            claims=[cap["claim_check"]["example"]],
        )

    agent = CalculationAgent(client, author, reviewer, notify=notify)
    card = run(agent.basis("按登记工时计价"))
    assert card["status"] == "needs_input" and notice[0][1] == "bonus_read"
    assert not agent.reviews
    assert client.calls[-1] == "bonus_check_claims"
    assert run(agent.basis("重复提交")) == card
    assert run(agent.allocate("不得绕过此问题", confirmed_basis_id="irrelevant")) == card
    assert run(agent.resume(card["issue_id"], action="pause")) == card
    with pytest.raises(ValueError):
        run(agent.resume("stale", action="accept"))
    final = run(agent.resume(card["issue_id"], action="accept"))
    assert final["status"] == "agent_reviewed"
    assert client.calls.count("bonus_calculate") == 1
    with pytest.raises(ValueError):
        run(agent.resume(card["issue_id"], action="accept"))


def test_after_calculation_objection_uses_full_result_and_fresh_final_review(tmp_path, calc):
    from bonus_agent.calculation_attestation import independent

    cap = calc.call("bonus_capabilities")
    receipt = calc.call("bonus_calculate", plan=cap["example"])
    key = receipt["result_id"]
    rows = calc.call("bonus_read", view="objects", result_id=key)["items"]
    guide = tmp_path / "brief.txt"
    guide.write_text("issue", encoding="utf8")
    scope = {"period": "2030Q4"}
    inv = dict(scope=scope, documents={"brief.txt": "工时单价为3.5元"}, sheets={})
    b = dict(primary="work", keys=["$row"], tables={})
    d = dict(metrics=dict(amount=["amount", "M.units*3.5", "brief"], units=["units", "M.t", "表"]))
    review = dict(
        version=key[:16], verdict="revise", issues=["漏乘单价？"], evidence=["查表", "核对明细", "范围"]
    )
    design = dict(
        view="objects",
        reason="独立重算单价",
        tests=[
            dict(ref="R1", quote="工时单价为3.5元", actual="M.amount", expected="M.units*3.5", when="True")
        ],
    )
    actor = Actor(
        review,
        design,
        dict(action="保留现有算式", evidence="8工时已乘单价", quote="M.units*3.5"),
        dict(review, verdict="pass", issues=[]),
    )
    args = (Calls(calc), actor, tmp_path / "host", [guide], scope, [])

    def verify(h):
        return run(independent(h.model, inv, b, d, receipt, rows, h.j.capture))

    host = conversation(*args)
    with pytest.raises(WaitingForUser) as err:
        verify(host)
    assert not host.j.has("basis-verified")
    resumed = conversation(*args, issue=err.value.card["issue_id"], choice="accept")
    assert verify(resumed)["result_id"] == key
    assert [x[0] for x in actor.calls] == [
        "independent_basis",
        "review_probe",
        "adjudicate_basis",
        "final_verdict_basis",
    ]
    assert args[0].calls == ["bonus_check_claims"]
    assert not resumed.j.has("local-confirmation")


@pytest.mark.parametrize(
    "value,expected",
    [
        (True, "pause"),
        (None, "pause"),
        ("1", "accept"),
        ("2 以签收为准", "amend"),
        ("2", "pause"),
        ("3", "pause"),
        ("", "pause"),
    ],
)
def test_openwebui_does_not_infer_user_consent(value, expected):
    import json
    from integrations.openwebui_bonus_questions import Tools

    async def event(payload):
        assert payload["type"] == "input" and "不批准" in payload["data"]["message"]
        return value

    params = (
        "a" * 64,
        "应按哪天计奖",
        "制度第一条",
        "影响两单",
        "一单跨月",
        "按发货日",
        event,
        {"id": "user"},
    )
    answer = json.loads(run(Tools().bonus_ask_user(*params)))
    assert answer["action"] == expected and not answer["approved"]
    if value == "1":
        brief = (*params[:5], "", *params[6:])
        assert json.loads(run(Tools().bonus_ask_user(*brief)))["action"] == "pause"


def test_changed_evidence_cannot_reuse_an_accepted_reply_or_replay_billing(tmp_path):
    f = tmp_path / "guide.txt"
    f.write_text("fees", encoding="utf8")
    a = Actor(["bad"], dict(supported=True, proof="ok"))
    args = (None, a, tmp_path / "issue", [f], {"period": "2030Q4"}, [])

    def ask(host):
        return run(host.model.request("project_contract", "check", dict(data=1)))

    h = conversation(*args)
    with pytest.raises(WaitingForUser) as first:
        ask(h)
    with pytest.raises(WaitingForUser):
        conversation(*args)
    assert len(a.calls) == 1
    active = conversation(*args, issue=first.value.card["issue_id"], choice="accept")
    assert ask(active)["supported"] and len(a.calls) == 2
    reply = active.j.read("reply-" + first.value.card["issue_id"])
    active.j.put("reply-" + reply["issue_id"], dict(reply, note="changed"))
    with pytest.raises(NeedEvidence, match="答复"):
        conversation(*args)


def test_after_human_reply_only_the_rejected_field_can_change(tmp_path):
    from tests.test_calculation_feedback import trips, dimensions

    guide = tmp_path / "guide.txt"
    guide.write_text("按里程计价", encoding="utf8")
    model = Actor(dimensions(), dict(tables=["road"]))
    args = (None, model, tmp_path / "client", [guide], {"period": "2030Q4"}, [])

    def ask(h):
        return run(h.model.request("line_dimensions", "核对表", trips()))

    with pytest.raises(WaitingForUser) as first:
        ask(conversation(*args))
    card = first.value.card
    assert card["details"]["field"] == "tables"
    result = ask(conversation(*args, issue=card["issue_id"], choice="accept"))
    assert result == dict(dimensions(), tables=["road"])
    assert len(model.calls) == 2 and model.calls[1][1]["correction"]["field"] == "tables"
    assert ask(conversation(*args)) == result and len(model.calls) == 2


def test_interactive_connect_error_stops_before_retry_and_releases_reservation(tmp_path, monkeypatch):
    import httpx
    from types import SimpleNamespace
    from bonus_agent.calculation_session import DeepSeekSession, Meter, SessionStop

    async def failed(*args, **kwargs):
        raise httpx.ConnectTimeout("unreachable")

    monkeypatch.setattr(httpx.AsyncClient, "post", failed)
    ai = object.__new__(DeepSeekSession)
    ai.meter = Meter(tmp_path / "ledger.sqlite", 50000)
    ai.interactive = False
    ai.models = [SimpleNamespace(model="flash", api_key="unused")]
    ai.stop = lambda: False
    ai.on_tick = lambda **event: None
    ai.run = "test"
    guide = tmp_path / "guide.txt"
    guide.write_text("test")
    h = conversation(None, ai, tmp_path / "host", [guide], {"period": "2030Q4"}, [])
    with pytest.raises(SessionStop, match="没有发出"):
        run(h.model.request("project_contract", "check", {}))
    assert ai.meter.summary() == dict(calls=1, used=0, reserved=0)


def test_claim_receipt_must_match_the_version_measurements_and_example(calc):
    from bonus_agent.calculation_challenge import check_report

    cap = calc.call("bonus_capabilities")
    subject = {"plan": cap["example"]}
    claims = [cap["claim_check"]["example"]]
    r = calc.call("bonus_check_claims", claims=claims, **subject)

    def verify():
        return check_report(r, claims, subject, "objects")

    assert verify()
    r["objects"] += 1
    assert not verify()
    r["objects"] -= 1
    r["reports"][0]["example"]["expected"] = "999"
    assert not verify()
    r["claims_digest"] = "other"
    with pytest.raises(NeedEvidence):
        verify()


def test_two_chat_clarifications_reach_allocation_and_the_exported_workbook(calc, tmp_path):
    import io
    import json
    import hashlib
    from openpyxl import load_workbook
    from bonus_agent.calculation_agent import CalculationAgent
    from integrations.openwebui_bonus_questions import Tools
    from tests.test_calculator_protocol import lab_plan, split

    client = Calls(calc)
    answers = ["按完成日", "X组分成七三开"]
    events = []

    async def interact(card):
        async def input_event(data):
            events.append(data["data"]["message"])
            return "2 " + answers[len(events) - 1]

        return json.loads(
            await Tools().bonus_ask_user(
                card["issue_id"],
                card["reason"],
                card["source"],
                card["impact"],
                "一笔 7 月完成的工单",
                "",
                input_event,
                {"id": "test"},
            )
        )

    async def author(_, p):
        facts = [x["answer"] for x in p.get("clarifications", [])]
        if not facts:
            return dict(
                question="按完成时间还是开单时间？", source="工单第4行", impact="影响第三季度的工单"
            )
        if len(facts) == 1 and p["stage"] == "allocation":
            assert facts == answers[:1]
            return dict(question="X组用哪个比例？", source="名单第2行", impact="影响两人金额")
        if p["stage"] == "allocation":
            assert facts == answers
            return dict(allocation=split())
        return dict(plan=lab_plan())

    async def reviewer(_, p):
        facts = [x["answer"] for x in p["clarifications"]]
        assert facts == (answers if p["stage"] == "allocation" else answers[:1])
        return dict(verdict="pass", result_id=p["result"]["result_id"], evidence="核对本批答复、日期和份额")

    agent = CalculationAgent(client, author, reviewer, ask_user=interact)
    basis = run(agent.basis("二季度工时"))
    assert basis["status"] == "agent_reviewed" and "bonus_allocate" not in client.calls
    version = basis["result"]["result_id"]
    people = run(agent.allocate("按名单", confirmed_basis_id=version))
    assert len(events) == 2 and len(agent.confirmed_facts[version]) == 1
    receipt = run(agent.export(people["result"]["result_id"]))
    from bonus_agent.calculation_workflow import export

    target = tmp_path / "allocation.xlsx"
    assert run(export(client, receipt["result_id"], target)) == receipt["sha256"]
    data = target.read_bytes()
    assert hashlib.sha256(data).hexdigest() == receipt["sha256"]
    book = load_workbook(io.BytesIO(data), data_only=True)
    try:
        assert book["汇总"]["B8"].value == 98
        assert sorted(row[4] for row in list(book["人员汇总"].values)[1:]) == [33.6, 64.4]
    finally:
        book.close()


def test_tool_disconnect_notifies_the_host_without_replaying_or_publishing_inputs():
    from bonus_agent.agent_transport import TransportError
    from bonus_agent.calculation_agent import CalculationAgent

    seen = []

    class Offline:
        async def call(self, name, **kwargs):
            seen.append(name)
            raise TransportError("未取得回执")

    async def notify(card):
        seen.append(card)

    agent = CalculationAgent(Offline(), None, None, notify=notify)
    with pytest.raises(TransportError):
        run(agent.basis("私有原文"))
    assert len(seen) == 2 and seen[0] == "bonus_capabilities"
    assert seen[1]["requires_confirmation"] and "私有原文" not in str(seen[1])


def test_business_question_keeps_user_visible_source_example_and_impact(tmp_path):
    guide = tmp_path / "guide.txt"
    guide.write_text("test")
    h = conversation(
        None,
        Actor(dict(question="用哪天？", source="工时表第 9 行", impact="影响两单", example="一单跨月")),
        tmp_path / "host",
        [guide],
        {"period": "2030Q4"},
        [],
    )
    with pytest.raises(WaitingForUser) as error:
        run(h.model.request("project_contract", "核查", {}))
    card = error.value.card
    assert "accept" not in card["choices"]
    assert all(text in card["message"] for text in ["用哪天", "第 9 行", "影响两单", "一单跨月"])
