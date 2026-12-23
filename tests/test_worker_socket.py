"""A chat starts work and disconnects. Only the worker can submit more nodes."""

import asyncio
import base64
from contextlib import suppress
from decimal import Decimal
import hashlib
import html
from io import BytesIO
import json
import re
import threading
from types import SimpleNamespace as Obj

import pytest

pytest.importorskip("mcp.server")
import httpx2
from openpyxl import load_workbook

from bonus_agent import agent_worker
from bonus_agent.agent_transport import MCPTransport
from bonus_agent.llm import LLM
from tests.test_agent_transport import serve  # noqa: F401 - loopback fixture
from tests.test_goal_award import Script, sources
from tests.test_mcp_author import setup_case
from tests.test_mcp_service import PW

pytestmark = [pytest.mark.verify, pytest.mark.reread, pytest.mark.evidence]


async def launch(url, inputs, *, prepare_only=False):
    async with MCPTransport(url) as chat:
        st = await chat.call(
            "bonus_create_case",
            request_id="watch-smoke",
            name="虚构试制奖",
            controller="external",
            period="2027-01",
            scenario="other_bonus",
            award_target="试制奖",
        )
        cid = st["case_id"]
        manifest = []
        for file in inputs:
            body = file.read_bytes()
            manifest.append(dict(name=file.name, sha256=hashlib.sha256(body).hexdigest()))
            st = await chat.call(
                "bonus_attach_materials",
                case_id=cid,
                version=st["version"],
                name=file.name,
                content_base64=base64.b64encode(body).decode(),
            )
        st = await chat.call(
            "bonus_finalize_materials", case_id=cid, version=st["version"], expected_files=manifest
        )
        if prepare_only:
            return cid, None
        job = await chat.call("bonus_start", case_id=cid, version=st["version"])
        return cid, job["run_id"]


async def approve_synthetic_preview(web, path):
    login = await web.post("/login", data=dict(username="ops", password=PW))
    assert login.status_code == 303
    page = (await web.get(path)).text
    form = {}
    for name in ["csrf", "scheme", "digest"]:
        match = re.search(r"""name=['"]""" + name + r"""['"] value=['"]([^'"]+)""", page)
        assert match, name
        form[name] = html.unescape(match[1])
    response = await web.post(path + "/confirm-totals", data=form)
    assert response.status_code == 303


def test_watcher_recovers_usage_over_mcp_without_starting_a_stopped_case(tmp_path, monkeypatch, serve):
    monkeypatch.setenv("BONUS_AGENT_DISPATCH", "1")
    app, key = setup_case(tmp_path, Script("direct"))
    monkeypatch.setenv("BONUS_CASE_BRIDGE_TOKEN", key)
    url = serve(app).removesuffix("/mcp") + "/internal/cases/mcp"
    args = Obj(url=url, allow_lan=False, state_dir=tmp_path / "worker", author_limit=300000, poll=0.05)
    monkeypatch.setattr(agent_worker, "build_author", lambda *_: pytest.fail("no model on receipt repair"))

    async def check():
        cid, run = await launch(url, sources(tmp_path))
        job = app.state.runner.jobs[cid]
        try:
            async with MCPTransport(url) as client:
                node = await client.call("bonus_next_node", case_id=cid, run_id=run, worker_id="a" * 32)
                entry = dict(ledger_id="b" * 32, sequence=1, stage="reserve", run_id=run,
                             node_id=node["node_id"], reserved=2000, used=0)
                await client.call("bonus_author_usage", case_id=cid, worker_id="a" * 32, **entry)
                await client.call("bonus_stop", case_id=cid, run_id=run)
                await asyncio.to_thread(job.thread.join, 30)
                assert not job.thread.is_alive() and not (await client.call("bonus_worker_jobs"))["cases"]
                before = await client.call("bonus_status", case_id=cid)
                folder = args.state_dir / agent_worker.digest(client.url)[:24]
                with agent_worker.Journal(folder, cid, args.author_limit) as journal:
                    journal.save(meter=dict(entry, stage="settle", used=270, reserved=0),
                                 used=270, reserved=0, owe_settlement=True)
                done = asyncio.Event()

                def observe(**msg):
                    if msg.get("status") == "RECEIPT_RETURNED":
                        done.set()

                monkeypatch.setattr(agent_worker, "event", observe)
                daemon = asyncio.create_task(agent_worker.watch(args))
                try:
                    await asyncio.wait_for(done.wait(), timeout=20)
                finally:
                    daemon.cancel()
                    await asyncio.gather(daemon, return_exceptions=True)
                after = await client.call("bonus_status", case_id=cid)
                assert before["status"] == after["status"] == "STOPPED"
                assert before["version"] == after["version"] and after["task"]["run_id"] == run
                assert before["budget"]["author_meter"]["reserved"] == 2000 and before["launch_blocked"]
                assert after["budget"]["author_meter"]["used"] == 270
                assert after["budget"]["author_meter"]["reserved"] == 0 and not after.get("launch_blocked")
                assert not journal.read()["owe_settlement"] and "bonus_resume" in after["next_action"]
        finally:
            if job.thread.is_alive():
                job.cancel = True
                await asyncio.to_thread(job.thread.join, 10)

    asyncio.run(check())


@pytest.mark.parametrize("mode", ["daemon", "single-follow", "start-and-stay"])
def test_watch_across_review_and_web_approval(tmp_path, monkeypatch, serve, mode):  # noqa: F811
    dispatch, stay = mode == "daemon", mode == "start-and-stay"
    monkeypatch.setenv("BONUS_AGENT_DISPATCH", "1" if dispatch else "0")
    # Keep the second run alive until the worker has independently discovered it.
    # The scripted reviewer otherwise finishes faster than the dispatch poll.
    second_run = threading.Event()

    class Reviewer(Script):
        def respond(self, node, data):
            if node == "settlement_review":
                assert second_run.wait(30), "worker did not rejoin after human approval"
            return super().respond(node, data)

    reviewer, agent = Reviewer("direct"), Script("direct")
    app, key = setup_case(tmp_path, reviewer)
    monkeypatch.setenv("BONUS_CASE_BRIDGE_TOKEN", key)
    url = serve(app).removesuffix("/mcp") + "/internal/cases/mcp"
    args = Obj(
        url=url,
        allow_lan=False,
        model="synthetic",
        state_dir=tmp_path / "ledger",
        author_limit=3000000,
        poll=0.1,
        watch=dispatch,
        follow=not dispatch and not stay,
        start=stay,
        stay=stay,
        resume=False,
    )
    events = []

    def progress(**fields):
        events.append(fields)
        runs = {e["run"] for e in events if e.get("run")}
        if len(runs) == 2:
            second_run.set()

    monkeypatch.setattr(agent_worker, "event", progress)

    # Simulate only the model provider. The node author, budgets, tool protocol,
    # read-source request, correction after a bad formula and web approval are real.
    def create(**kwargs):
        messages = kwargs["messages"]
        data = json.loads(messages[1]["content"])
        if data["current_node"] == "award/goal" and len(messages) == 2:
            text = '{"read_source":{"source":"S1","limit":2}}'
        else:
            if data["current_node"] == "award/goal":
                evidence = json.loads(messages[-1]["content"])["source_evidence"]
                assert evidence["items"][1]["values"] == ["A", 100, "甲"]
            text = agent.chat(messages[:2])
        usage = Obj(prompt_tokens=34, completion_tokens=12, total_tokens=46)
        return Obj(usage=usage, choices=[Obj(message=Obj(content=text), finish_reason="stop")])

    # Load the real route from a synthetic configuration. Only the provider
    # itself is mocked, so this also exercises the worker's configuration API.
    monkeypatch.setattr("bonus_agent.llm.load_config", lambda: {
        "providers": {"fixture": {"base_url": "https://offline.invalid/v1"}},
        "models": {"synthetic": {"model": "synthetic", "provider": "fixture"}},
    })

    def local_client(model, think):
        assert model.name == "synthetic" and model.checker_llm is None and not think
        return Obj(chat=Obj(completions=Obj(create=create)), close=lambda: None)

    monkeypatch.setattr(LLM, "_client", local_client)

    async def run():
        cid, run_id = await launch(url, sources(tmp_path), prepare_only=stay)
        args.case = cid
        before = await agent_worker.check_case(args)
        assert before["same_code"] is True and before["status"] in {"READY", "AWAITING_AGENT", "RUNNING"}
        assert not args.state_dir.exists()
        worker = asyncio.create_task(agent_worker.watch(args) if dispatch else agent_worker.safe_session(args, cid))

        async def wait_status(client, target):
            from tests.test_mcp_socket import ProgressDeadline
            progress = ProgressDeadline()
            while True:
                assert not any(e.get("status") == "PAUSED" for e in events), events
                if worker.done():
                    assert not dispatch and target == "OK" and worker.result() == "OK", events
                st = await client.call("bonus_status", case_id=cid)
                progress.check(st)
                if stay and st["status"] == "READY" and target == "AWAITING_TOTAL_CONFIRMATION":
                    await asyncio.sleep(0.05)
                    continue
                assert st["status"] in {"RUNNING", "AWAITING_AGENT", target}, st
                if st["status"] == target:
                    return st
                await asyncio.sleep(0.5)

        try:
            async with (
                MCPTransport(url) as observer,
                httpx2.AsyncClient(base_url=url.removesuffix("/internal/cases/mcp"), trust_env=False, timeout=45) as web,
            ):
                preview = await wait_status(observer, "AWAITING_TOTAL_CONFIRMATION")
                if stay:
                    run_id = preview["task"]["run_id"]
                    assert run_id
                assert preview["task"]["run_id"] == run_id
                assert any(Decimal(str(v)) == 9 for v in preview["preview_totals"].values())
                assert not (app.state.store.dir(cid) / "out" / "result.xlsx").exists()
                assert agent.calls == ["award/goal", "award/binding", "award/formula", "award/formula"]
                assert "basis_review" in reviewer.calls
                for _ in range(200):
                    if any(e.get("status") == "AWAITING_TOTAL_CONFIRMATION" for e in events):
                        break
                    await asyncio.sleep(0.05)
                else:
                    pytest.fail(str(events))
                await approve_synthetic_preview(web, preview["web_url"])
                final = await wait_status(observer, "OK")
                assert final["task"]["run_id"] != run_id
                budget = final["budget"]
                assert budget["author_meter"]["sequence"] == 5
                assert budget["author_meter"]["used"] == 230
                assert budget["combined"]["actual_used_tokens"] == budget["actual_used_tokens"] + 230
                assert budget["combined"]["reserved_tokens"] == 0
                assert "settlement_review" in reviewer.calls
                for _ in range(200):
                    exported = next((e for e in events if e.get("download_url")), None)
                    if exported:
                        break
                    await asyncio.sleep(0.05)
                assert exported and exported["status"] == "OK", events
                after = await agent_worker.check_case(args)
                assert after["same_code"] and after["synchronized"] and after["status"] == "OK"
                assert after["combined_remaining"] == budget["combined"]["remaining"]
                book = await web.get(exported["download_url"])
                assert book.status_code == 200
                assert hashlib.sha256(book.content).hexdigest() == exported["sha256"]
                wb = load_workbook(BytesIO(book.content), read_only=True, data_only=True)
                try:
                    rows = list(wb["人员汇总"].values)[1:]
                    assert {row[1]: row[3] for row in rows} == {"甲": 12, "乙": -3}
                finally:
                    wb.close()
                assert any(e.get("author_used") == 230 for e in events)
        finally:
            second_run.set()
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await asyncio.wait_for(worker, timeout=20)
            job = app.state.runner.jobs[cid]
            if job.thread.is_alive():
                job.cancel = True
                job.thread.join(5)

    asyncio.run(run())
