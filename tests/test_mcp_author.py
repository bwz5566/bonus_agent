"""Exercise the MCP protocol against the real runner and workbook engine."""

import asyncio
import httpx
import base64
import json
import secrets
from decimal import Decimal

import pytest

pytest.importorskip("mcp.server.mcpserver")
from fastapi.testclient import TestClient
from bonus_agent.llm import FakeLLM
from bonus_agent.web import Store, create_app
from tests.test_mcp_service import PW, Peer, seal
from tests.test_goal_award import Script, sources
from integrations import openwebui_bonus as plugin

pytestmark = [pytest.mark.verify, pytest.mark.reread, pytest.mark.evidence]


def setup_case(tmp_path, script, **opts):
    store = Store(tmp_path)
    store.users.add("ops", PW, ["editor", "approver"])
    key = secrets.token_urlsafe(40)

    def factory():
        def forbidden(messages):
            raise AssertionError("inner author called")

        primary = FakeLLM(forbidden, name="example-flash")
        primary.checker_llm = FakeLLM(script.chat, name="example-checker")
        return primary

    app = create_app(tmp_path, factory, mcp_user="ops", mcp_token=key+"-calc", legacy_case_token=key, **opts)
    return app, key


def prepare_order(peer, tmp_path, rule=None):
    order = peer.call(
        "bonus_create_case",
        name="试制",
        controller="external",
        scenario="other_bonus",
        period="2027-01",
        award_target="试制奖",
        request_id="test",
    )
    assert order["controller"] == "external"
    cid = order["case_id"]
    for p in sources(tmp_path):
        body = rule.encode() if rule and p.suffix == ".txt" else p.read_bytes()
        order = peer.call(
            "bonus_attach_materials",
            case_id=cid,
            version=order["version"],
            name=p.name,
            content_base64=base64.b64encode(body).decode(),
        )
    return seal(peer, order)


def start(peer, tmp_path, rule=None):
    order = prepare_order(peer, tmp_path, rule)
    cid = order["case_id"]
    result = peer.call("bonus_start", case_id=cid, version=order["version"])
    return dict(case_id=cid, run_id=result["run_id"])


def drive(peer, state, run, author):
    nodes = []
    for _ in range(25):
        st = peer.call("bonus_next_node", **run)
        if st["status"] == "RUNNING":
            continue
        if st["status"] != "AWAITING_AGENT":
            job = state.runner.jobs[run["case_id"]]
            if st["status"] == "FAILED":
                out = state.store.dir(run["case_id"]) / "out"
                cp = out / "commission_checkpoint.json"
                if cp.exists():
                    print(json.loads(cp.read_text(encoding="utf8")).get("technical_traceback"))
                pytest.fail(str(job.message))
            return st, nodes
        node = st["node"]
        assert st["requirements"]
        nodes.append(node)
        fields = dict(**run, node_id=st["node_id"])
        if node == "award/goal":
            source = peer.call("bonus_read_source", source="S1", **fields)
            assert source["items"][1]["values"] == ["A", 100, "甲"]
            assert "试制" in peer.call("bonus_read_source", source="R1", **fields)["text"]
            peer.call("bonus_read_source", source="../expected", error=True, **fields)
            peer.call("bonus_submit_node", error=True, **dict(fields, run_id="wrong"), response={"x": 1})
        candidate = author.respond(node, st["packet"]["input"])
        assert peer.call("bonus_submit_node", **fields, response=candidate)["accepted"]
        peer.call("bonus_submit_node", error=True, **fields, response=candidate)
    pytest.fail("no terminal status")


@pytest.mark.parametrize("via", ["mcp", "chat"])
def test_manual_stop_round_survives_restart_and_only_explicit_resume(tmp_path, via):
    from bonus_agent import case as cs, commission_revision as revision

    app, key = setup_case(tmp_path, Script("direct"))
    with TestClient(app, base_url="http://127.0.0.1:8080") as http:
        peer = Peer(http, key)
        run = start(peer, tmp_path)
        cid = run["case_id"]
        for _ in range(10):
            node = peer.call("bonus_next_node", **run)
            if node["status"] != "RUNNING":
                break
        assert node["status"] == "AWAITING_AGENT"
        assert peer.call("bonus_stop", **run)["stopping"]
        job = app.state.runner.jobs[cid]
        job.thread.join(30)
        assert not job.thread.is_alive()
        out = app.state.store.dir(cid) / "out"
        saved = cs.load_case(out)
        state = revision.state_of(saved)
        assert state["status"] == saved["rounds"][-1]["status"] == job.result == "STOPPED"
        assert not saved["rounds"][-1]["failure_context"] and not (out / "result.xlsx").exists()
        assert state["events"][-1]["status"] == "STOPPED"
        assert not state.get("adaptive_diagnostic")
        st = peer.call("bonus_status", case_id=cid)
        assert st["status"] == "STOPPED" and "bonus_resume" in st["next_action"]
        assert "已按要求停止" in app.state.store.chat(cid)[-1]["text"]
        # Read the persisted receipt, as after a service restart.
        app.state.runner.jobs.pop(cid)
        again = peer.call("bonus_diagnose", case_id=cid)
        assert again["status"] == "STOPPED" and again["task"]["cancelled"]
        assert not again["error"] and not again["failure"]
        assert again["budget"] == st["budget"] and again["task"]["run_id"] == run["run_id"]
        assert cid not in app.state.runner.jobs
        peer.call("bonus_submit_node", error=True, **run, node_id=node["node_id"], response={"x": 1})
        http.post("/login", data=dict(username="ops", password=PW), follow_redirects=False)
        html = http.get(st["web_url"]).text
        assert "已按要求停止" in html and "从已保存的进度继续核算" in html
        assert ">重试</button>" not in html
        if via == "chat":
            assert f"name='resume_version' value='{again['version']}'" in html
            csrf = app.state.store.csrf(http.cookies["bonus_session"])

            def send(version):
                return http.post(f"/cases/{cid}/chat", follow_redirects=False, data={
                    "csrf": csrf, "text": "继续核算", "resume_version": version,
                })

            assert send("outdated").status_code == 409 and cid not in app.state.runner.jobs
            assert send(again["version"]).status_code == 303
            next_run = app.state.runner.jobs[cid].run_id
        else:
            job = peer.call("bonus_resume", case_id=cid, version=again["version"])
            assert job["accepted"]
            next_run = job["run_id"]
        assert next_run != run["run_id"]
        resumed, _ = drive(peer, app.state, dict(case_id=cid, run_id=next_run), Script("direct"))
        assert resumed["status"] == "AWAITING_TOTAL_CONFIRMATION"
        if via == "chat":
            assert send(again["version"]).status_code in (303, 409)
            assert peer.call("bonus_status", case_id=cid)["status"] == "AWAITING_TOTAL_CONFIRMATION"
        assert not revision.active(revision.load(out))
        assert not (out / "result.xlsx").exists()


def test_old_cancel_needs_matching_attempt_and_real_failure_wins():
    from bonus_agent.case_service import stopped_round

    msg = "已停止等待外部 Agent，保留已验收的节点。"
    last = dict(n=4, status="FAILED", error=msg)
    fixed = dict(status="FAILED", attempt_run_id="stop", attempt_round=4, error=msg)
    task = dict(run_id="stop", cancelled=True, phase="calculation", status="done", result="FAILED")
    assert stopped_round(last, fixed, task)
    for bad in (dict(run_id="other"), dict(cancelled=False), dict(phase="approval"), dict(status="failed")):
        assert not stopped_round(last, fixed, {**task, **bad})
    assert not stopped_round(dict(last, n=3), fixed, task)
    assert not stopped_round(last, {}, task)
    for error in ("未及时收到外部 Agent 的节点答复，已暂停。", "无法绑定公式。", msg + "另有错误"):
        assert not stopped_round(dict(last, error=error), dict(fixed, error=error), task)


def test_real_worker_pause_survives_cancel_during_slot_reacquisition():
    from types import SimpleNamespace
    from bonus_agent.external_author import NodeChannel, worker_pause_message
    from bonus_agent.llm import CalculationStopped, RunBudgetError

    job = SimpleNamespace(run_id="run", cancel=False)
    runner = SimpleNamespace(_progress=lambda *a: None)
    channel = NodeChannel(runner, job)
    channel.response = RunBudgetError(worker_pause_message("usage_unknown"))
    runner.slots = SimpleNamespace(release=lambda: None, acquire=lambda: setattr(job, "cancel", True))
    with pytest.raises(RunBudgetError) as caught:
        channel.request("award/goal", "read", {}, None)
    assert not isinstance(caught.value, CalculationStopped)
    assert str(caught.value) == worker_pause_message("usage_unknown")


def test_external_author(tmp_path):
    checker = Script("direct")
    app, key = setup_case(tmp_path, checker)
    with TestClient(app, base_url="http://127.0.0.1:8080") as http:
        peer = Peer(http, key)
        run = start(peer, tmp_path)
        st, nodes = drive(peer, app.state, run, Script("direct"))
        assert st["status"] == "AWAITING_TOTAL_CONFIRMATION", st
        assert nodes == ["award/goal", "award/binding", "award/formula", "award/formula"]
        assert "basis_review" in checker.calls
        assert "award/formula" not in checker.calls


class Rates(Script):
    def __init__(self, rate):
        super().__init__("direct", question=True)
        self.rate = rate

    def respond(self, node, data):
        output = super().respond(node, data)
        if node == "award/formula":
            if "questions" in output:
                output["questions"][0].update(
                    text="《口径》第1行列出两档，试制奖选哪档？",
                    identified="基础档10%，提高档20%",
                    missing="本批档位",
                    impact="影响计奖额",
                    example="例如100元，基础档10元，提高档20元。",
                    options=["基础档10%", "提高档20%"],
                )
            elif "correct" in data:
                choice = "提高档20%" in str(data["answers"])
                output["metrics"]["award"]["expr"] = "S1.B * 0.2" if choice else "S1.B * 0.1"
        if node == "basis_review":
            output["checked_total"] = str(90 * self.rate)
        return output


@pytest.mark.parametrize("choice,rate", [("1", Decimal("0.1")), ("2", Decimal("0.2"))])
def test_verified_dialog_changes_result(tmp_path, monkeypatch, choice, rate):
    secret = secrets.token_urlsafe(40)
    app, key = setup_case(tmp_path, Rates(rate), decision_token=secret, decision_user="owner")
    transport = httpx.ASGITransport(app=app)
    client = httpx.AsyncClient
    monkeypatch.setattr(
        plugin.httpx, "AsyncClient", lambda **kwargs: client(transport=transport, **kwargs)
    )
    tool = plugin.Tools()
    tool.valves.server_url = "http://127.0.0.1:8080"
    tool.valves.decision_token = secret
    with TestClient(app, base_url=tool.valves.server_url) as http:
        peer = Peer(http, key)
        run = start(
            peer,
            tmp_path,
            "试制奖按每条明细的计奖额计奖，基础档10%，提高档20%，待选择。包含冲减，按分汇总。",
        )
        cid = run["case_id"]
        first, nodes = drive(peer, app.state, run, Rates(rate))
        assert first["status"] == "NEEDS_CONFIRMATION", first
        assert first["chat_decisions"]
        dialogs = []

        def act(*replies, uid="owner"):
            it = iter(replies)

            async def event(payload):
                dialogs.append(payload)
                return next(it)

            return asyncio.run(tool.bonus_user_decision(cid, {"id": uid}, event))

        def preview():
            return asyncio.run(plugin._request(tool.valves, "owner", cid, "preview"))

        assert "未提交" in act(uid="stranger")
        assert dialogs == []
        assert "未提交" in act(False)
        assert "未提交" in act("1", {"error": "offline"})
        assert "未提交" in act("2", False)
        assert peer.call("bonus_status", case_id=cid)["version"] == first["version"]
        tool.valves.decision_token = key
        assert "未提交" in act()
        tool.valves.decision_token = secret
        q = preview()
        assert q["options"] == ["基础档10%", "提高档20%"]
        http.post("/login", data=dict(username="ops", password=PW), follow_redirects=False)
        csrf = app.state.store.csrf(http.cookies["bonus_session"])
        assert first["version"] in http.get(first["web_url"]).text
        res = act(choice, True)
        assert "run_id" in res, res
        run["run_id"] = json.loads(res)["run_id"]
        second, nodes = drive(peer, app.state, run, Rates(rate))
        assert second["status"] == "AWAITING_TOTAL_CONFIRMATION", second
        assert nodes == ["award/formula", "award/formula"]
        stale = http.post(
            first["web_url"] + "/answers",
            data={"csrf": csrf, "answer_version": first["version"], "ans_" + q["question_id"]: "0"},
            follow_redirects=False,
        )
        assert stale.status_code == 409
        with monkeypatch.context() as patch:
            users = app.state.store.users
            roles = users.load()
            roles["ops"]["roles"] = ["editor"]
            patch.setattr(users, "load", lambda: roles)
            displayed = len(dialogs)
            assert "未提交" in act(True)
            assert len(dialogs) == displayed
        with pytest.raises(httpx.HTTPStatusError):
            asyncio.run(
                plugin._request(tool.valves, "owner", cid, "commit", receipt=q["receipt"], choice=0)
            )
        assert "未提交" in act({"error": "offline"})
        assert peer.call("bonus_status", case_id=cid)["version"] == second["version"]
        card = preview()
        assert Decimal(card["pool"]) == 90 * rate
        res = act(True)
        assert "run_id" in res, res
        assert card["digest"][:16] in dialogs[-1]["data"]["message"]
        run["run_id"] = json.loads(res)["run_id"]
        last, nodes = drive(peer, app.state, run, Rates(rate))
        assert last["status"] == "OK", last
        assert not nodes
        kw = dict(case_id=cid, version=last["version"])
        people = peer.call("bonus_result", view="people", **kw)["items"]
        assert {p["name"]: Decimal(p["amount"]) for p in people} == {"甲": 120 * rate, "乙": -30 * rate}
        assert peer.call("bonus_export", **kw)["sha256"]
        with pytest.raises(httpx.HTTPStatusError):
            asyncio.run(plugin._request(tool.valves, "owner", cid, "commit", receipt=card["receipt"]))


@pytest.mark.parametrize("repair_reference", [False, True])
def test_sales_adaptive_author_and_web_approval(tmp_path, repair_reference):
    from tests.test_adaptive_commission_workflow import _write_sources, Contracts, fixture
    from bonus_agent.web import pending_basis_confirmations
    from bonus_agent import case as cs

    contracts = Contracts()

    class Review:
        chat = staticmethod(contracts.reviewer)

    app, key = setup_case(tmp_path, Review())
    with TestClient(app, base_url="http://127.0.0.1:8080") as http:
        peer = Peer(http, key)
        st = peer.call(
            "bonus_create_case",
            controller="external",
            scenario="sales_commission",
            name="虚构销售",
            period="2027-01",
            request_id="sales",
        )
        cid = st["case_id"]
        for p in _write_sources(tmp_path / "inputs"):
            st = peer.call(
                "bonus_attach_materials",
                case_id=cid,
                version=st["version"],
                name=p.name,
                content_base64=base64.b64encode(p.read_bytes()).decode(),
            )
        st = seal(peer, st)
        job = peer.call("bonus_start", case_id=cid, version=st["version"])

        def advance(job, goal):
            seen = []
            args = dict(case_id=cid, run_id=job["run_id"])
            for _ in range(90):
                step = peer.call("bonus_next_node", **args)
                if step["status"] == "RUNNING":
                    continue
                if step["status"] != "AWAITING_AGENT":
                    if step["status"] != goal:
                        print(app.state.runner.jobs[cid].message, seen)
                        print(peer.call("bonus_diagnose", case_id=cid).get("error"))
                    assert step["status"] == goal
                    return step, seen
                seen.append(step["node"])
                fields = dict(**args, node_id=step["node_id"])
                if "json_part" in step:
                    data = step["json_part"]
                    while step["next_offset"] is not None:
                        step = peer.call("bonus_next_node", **fields, offset=step["next_offset"])
                        data += step["json_part"]
                    packet = json.loads(data)["packet"]
                else:
                    packet = step["packet"]
                if packet["current_node"] == "adaptive/source_inventory":
                    # The Web store sorts uploads. Bind the simulated author's fixture
                    # to the actual sheet IDs of THIS case, not the CLI fixture order.
                    actual = {s["file"]: s["id"] for s in packet["input"]["sheets"]}
                    original = fixture()[0].sheets
                    for dataset in contracts.ds.values():
                        for src in dataset["sources"]:
                            src["sheet"] = actual[original[src["sheet"]].file]
                reply = contracts.reply([{"content": json.dumps(packet, ensure_ascii=False)}])
                if repair_reference and packet["current_node"] == "reference_mapping":
                    if seen.count("reference_mapping") == 1:
                        reply["checks"] = [dict(id="by_contract", rules=[contracts.rid("ref")],
                            expr={"op": "one_row", "args": [{"key": "agreement"}]}, message="合同须有一条回款记录")]
                    else:
                        from tests.test_adaptive_program import op, query, key as lookup
                        edit = packet["input"]["reference_edit"]
                        assert edit["path"] == ["checks", 0, "expr"]
                        expr = op("eq", query("collection", "count", match={"agreement": lookup("agreement")}), 1)
                        reply = {"reference_edit": {"id": edit["id"], "replacement": expr}}
                peer.call("bonus_submit_node", **fields, response=reply)
            pytest.fail("did not finish adaptive calculation")

        st, nodes = advance(job, "AWAITING_TOTAL_CONFIRMATION")
        assert contracts.corrections == 1 and "scope_mapping" in nodes
        assert nodes.count("reference_mapping") == (2 if repair_reference else 1)
        out = app.state.store.dir(cid) / "out"
        scheme, basis, digest = next(pending_basis_confirmations(cs.load_case(out), out))
        assert Decimal(basis["pool"]) == Decimal("108.80")
        http.post("/login", data=dict(username="ops", password=PW), follow_redirects=False)
        csrf = app.state.store.csrf(http.cookies["bonus_session"])
        response = http.post(
            st["web_url"] + "/confirm-totals",
            data=dict(csrf=csrf, scheme=scheme, digest=digest),
            follow_redirects=False,
        )
        assert response.status_code == 303
        last, nodes = advance({"run_id": app.state.runner.jobs[cid].run_id}, "OK")
        assert "adaptive/roster/mapping" in nodes
        status = peer.call("bonus_status", case_id=cid)
        info = status["experience"]
        assert info["recorded_rounds"] == 2 and info["last_recorded_round"] == status["round"]
        assert info["source_units"] == info["formula_passed"] == 0
        assert info["description"] in http.get(st["web_url"]).text
        query = dict(case_id=cid, version=last["version"])
        counts = peer.call("bonus_result", **query)
        assert counts["people_count"] == 2 and counts["pending_category_count"] == 1
        assert counts["recipient_count"] == 3
        named = peer.call("bonus_result", **query, view="individuals")
        waiting = peer.call("bonus_result", **query, view="pending")
        assert named["count"] == 2 and {r["id"] for r in named["items"]} == {"A001", "B001"}
        assert waiting["count"] == 1 and Decimal(waiting["items"][0]["amount"]) == Decimal("12.80")
        assert waiting["items"][0]["destination"] == "pending"
        rows = peer.call("bonus_result", **query, view="people")["items"]
        assert {r["id"]: Decimal(r["amount"]) for r in rows} == {
            "A001": Decimal("65.28"),
            "B001": Decimal("30.72"),
            "售后服务待分配": Decimal("12.80"),
        }


def test_user_switch_stop_revoke_and_lease(tmp_path, monkeypatch):
    from tests.test_mcp_service import new

    secret = secrets.token_urlsafe(40)
    app, key = setup_case(tmp_path, Script(), decision_token=secret, decision_user="owner")
    transport = httpx.ASGITransport(app=app)
    client = httpx.AsyncClient
    monkeypatch.setattr(
        plugin.httpx, "AsyncClient", lambda **kwargs: client(transport=transport, **kwargs)
    )
    tool = plugin.Tools()
    tool.valves.server_url = "http://127.0.0.1:8080"
    tool.valves.decision_token = secret
    with TestClient(app, base_url=tool.valves.server_url) as http:
        peer = Peer(http, key)
        original = new(peer)
        cid = original["case_id"]
        assert original["controller"] == "internal"

        def switch(ok, target="external"):
            async def event(payload):
                assert payload["type"] == "confirmation"
                return ok

            return asyncio.run(tool.bonus_switch_controller(cid, target, {"id": "owner"}, event))

        assert "未切换" in switch({"error": "timeout"})
        assert json.loads(switch(True))["controller"] == "external"
        st = peer.call("bonus_status", case_id=cid)
        http.post("/login", data=dict(username="ops", password=PW), follow_redirects=False)
        csrf = app.state.store.csrf(http.cookies["bonus_session"])
        path = st["web_url"] + "/agent-access"

        def change(**data):
            return http.post(path, data=dict(csrf=csrf, **data), follow_redirects=False)

        assert change(version=original["version"], controller="internal").status_code == 409
        assert "切回网页自动编制" in http.get(st["web_url"]).text
        for p in sources(tmp_path):
            st = peer.call(
                "bonus_attach_materials",
                case_id=cid,
                version=st["version"],
                name=p.name,
                content_base64=base64.b64encode(p.read_bytes()).decode(),
            )
        st = seal(peer, st)
        job = peer.call("bonus_start", case_id=cid, version=st["version"])
        args = dict(case_id=cid, run_id=job["run_id"])
        for _ in range(10):
            node = peer.call("bonus_next_node", **args)
            if node["status"] != "RUNNING":
                break
        assert node["status"] == "AWAITING_AGENT"
        assert "未核实" in switch(True, "internal")
        peer.call(
            "bonus_submit_node",
            error=True,
            **dict(args, case_id=("1" if cid[0] == "0" else "0") + cid[1:]),
            node_id=node["node_id"],
            response={"x": 1},
        )
        assert peer.call("bonus_stop", **args)["stopping"]
        worker = app.state.runner.jobs[cid]
        worker.thread.join(30)
        assert not worker.thread.is_alive()
        peer.call("bonus_submit_node", error=True, **args, node_id=node["node_id"], response={"x": 1})
        st = peer.call("bonus_status", case_id=cid)
        assert change(version=st["version"], controller="internal").status_code == 303
        assert peer.call("bonus_status", case_id=cid)["controller"] == "internal"
        assert change(grant="0").status_code == 303
        peer.call("bonus_status", case_id=cid, error=True)


def test_node_timeout_and_pagination():
    import threading
    from types import SimpleNamespace
    from bonus_agent.external_author import NodeChannel
    from bonus_agent.llm import RunBudgetError

    slots = threading.BoundedSemaphore(1)
    runner = SimpleNamespace(slots=slots, _progress=lambda *a: None)
    job = SimpleNamespace(run_id="a", cancel=False)
    channel = NodeChannel(runner, job, timeout=2)
    payload = {"x": "源" * 71000, "api_key": "private"}

    def run():
        with slots, pytest.raises(RunBudgetError):
            channel.request("mapping", "只看该表", payload, None)

    thread = threading.Thread(target=run)
    thread.start()
    with channel.condition:
        assert channel.condition.wait_for(lambda: channel.pending, timeout=3)
    assert slots.acquire(timeout=1)
    slots.release()
    page = channel.read("")
    raw = page["json_part"]
    with pytest.raises(ValueError):
        channel.read("", page["next_offset"])
    while page["next_offset"] is not None:
        page = channel.read(page["node_id"], page["next_offset"])
        raw += page["json_part"]
    assert json.loads(raw) == {"requirements": "只看该表", "packet": {"x": payload["x"]}}
    thread.join(6)
    assert not thread.is_alive() and not channel.read()
    with pytest.raises(ValueError):
        channel.submit(page["node_id"], {"test": True})


def test_standalone_reclaims_shared_case(tmp_path):
    app, key = setup_case(tmp_path, Script())
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        st = Peer(client, key).call(
            "bonus_create_case",
            request_id="handover",
            name="临时",
            scenario="sales_commission",
            period="2027-01",
            controller="external",
        )
    standalone = create_app(tmp_path, lambda: None)
    with TestClient(standalone) as browser:
        browser.post("/login", data=dict(username="ops", password=PW), follow_redirects=False)
        csrf = standalone.state.store.csrf(browser.cookies["bonus_session"])
        assert "撤回 Agent 访问并切回网页编制" in browser.get(st["web_url"]).text
        response = browser.post(
            st["web_url"] + "/agent-access", data=dict(csrf=csrf, grant="0"), follow_redirects=False
        )
        assert response.status_code == 303
        meta = standalone.state.store.meta(st["case_id"])
        assert meta["controller"] == "internal" and not meta["agent_user"]


def test_bridge_requires_separate_identity(tmp_path):
    store = Store(tmp_path)
    store.users.add("ops", PW, ["editor", "approver"])
    key = secrets.token_urlsafe(40)
    for token, uid in ((key, "owner"), (None, "owner"), (secrets.token_urlsafe(40), None)):
        with pytest.raises(ValueError):
            create_app(
                tmp_path,
                lambda: None,
                mcp_user="ops",
                mcp_token=key+"-calc", legacy_case_token=key,
                decision_token=token,
                decision_user=uid,
            )
