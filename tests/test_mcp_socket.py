"""A real loopback socket and the official MCP client. No external requests."""

import asyncio
import secrets
import socket
import threading
import time

import pytest

pytest.importorskip("mcp.server")
import httpx2
import uvicorn
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client

from bonus_agent.web import create_app, Store

pytestmark = [pytest.mark.verify, pytest.mark.reread, pytest.mark.evidence]


class ProgressDeadline:
    """Bound stalled and endlessly changing test runs independently of polling speed."""
    def __init__(self):
        self.deadline = time.monotonic() + 480
        self.idle = time.monotonic() + 90
        self.last = None

    def check(self, st):
        job = st.get("task") or {}
        mark = (st["status"], job.get("steps"), st.get("node_id"))
        now = time.monotonic()
        if now >= self.deadline or now >= self.idle:
            raise TimeoutError(f"等待超时，最后进度 {self.last}，当前 {mark}")
        if mark != self.last:
            self.last = mark
            self.idle = now + 90


async def full_case(conn, base, password, inputs, external=False):
    """Only the two LLM roles are simulated. Use independent clients for human and Agent."""
    import base64
    from decimal import Decimal
    import hashlib
    import html
    import re

    async def call(tool, **args):
        r = await conn.call_tool(tool, args)
        assert not r.is_error, r.content
        return r.structured_content

    st = await call(
        "bonus_create_case",
        name="带冲减的明细",
        request_id="full-case-" + str(external),
        controller="external" if external else "internal",
        scenario="other_bonus",
        period="2027-01",
        award_target="试制奖",
    )
    cid = st["case_id"]
    manifest = []
    for file in inputs:
        manifest.append(dict(name=file.name, sha256=hashlib.sha256(file.read_bytes()).hexdigest()))
        st = await call(
            "bonus_attach_materials",
            case_id=cid,
            version=st["version"],
            name=file.name,
            content_base64=base64.b64encode(file.read_bytes()).decode(),
        )
        assert st["status"] == "NEEDS_MATERIAL_CONFIRMATION"
    st = await call(
        "bonus_finalize_materials", case_id=cid, version=st["version"], expected_files=manifest
    )
    assert st["status"] == "READY" and not st["task"]
    job = await call("bonus_start", case_id=cid, version=st["version"])
    if external:
        from tests.test_goal_award import Script

        external_agent = Script("direct")
        run = dict(case_id=cid, run_id=job["run_id"])
        progress = ProgressDeadline()
        while True:
            node = await call("bonus_next_node", **run)
            progress.check(node)
            if node["status"] == "RUNNING":
                continue
            if node["status"] != "AWAITING_AGENT":
                break
            output = external_agent.respond(node["node"], node["packet"]["input"])
            await call("bonus_submit_node", **run, node_id=node["node_id"], response=output)

    async def wait_for(status):
        progress = ProgressDeadline()
        while True:
            task = await call("bonus_status", case_id=cid)
            progress.check(task)
            if task["status"] != "RUNNING":
                assert task["status"] == status, task
                return task
            await asyncio.sleep(0.4)

    preview = await wait_for("AWAITING_TOTAL_CONFIRMATION")
    assert any(Decimal(str(x)) == 9 for x in preview["preview_totals"].values())
    async with httpx2.AsyncClient(base_url=base, trust_env=False, timeout=60) as browser:
        response = await browser.post("/login", data=dict(username="ops", password=password))
        assert response.status_code == 303
        url = preview["web_url"]
        page = (await browser.get(url)).text

        def field(name):
            found = re.search(r"""name=['"]""" + name + r"""['"] value=['"]([^'"]+)""", page)
            assert found, name
            return html.unescape(found[1])

        data = {k: field(k) for k in ["csrf", "scheme", "digest"]}
        response = await browser.post(url + "/confirm-totals", data=data)
        assert response.status_code == 303
        result = await wait_for("OK")
        args = dict(case_id=cid, version=result["version"])
        view = await call("bonus_result", view="people", **args)
        assert {p["name"]: Decimal(p["amount"]) for p in view["items"]} == {"甲": 12, "乙": -3}
        link = await call("bonus_export", **args)
        assert result["web_link"] == base + result["web_url"]
        assert link["download_link"] == base + link["download_url"]
        assert link["download_link"].endswith(f"/exports/{result['version']}/{link['sha256']}/result.xlsx")
        book = await browser.get(link["download_link"])
        assert book.status_code == 200
        assert hashlib.sha256(book.content).hexdigest() == link["sha256"]


async def handshake(url, token, mode, password, inputs):
    async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + token}, trust_env=False) as http:
        transport = streamable_http_client(url, http_client=http)
        async with Client(transport, mode=mode) as conn:
            tools = await conn.list_tools()
            assert {"bonus_status", "bonus_finalize_materials"} <= {tool.name for tool in tools.tools}
            trial = await conn.call_tool(
                "bonus_simulate",
                dict(amount="100", rates={"A": "10%", "path": "12%", "B": "25%"}, digits=2),
            )
            assert (
                not trial.is_error and trial.structured_content["scenarios"]["path"]["amount"] == "12.00"
            )
            bad_precision = await conn.call_tool(
                "amount_reconcile",
                {"values": ["12.345"], "expected": "12.35", "digits": 2, "line_digits": False},
            )
            assert bad_precision.is_error and "整数" in bad_precision.content[0].text
            trial = await conn.call_tool(
                "amount_reconcile",
                {"values": ["-8.005", "10.00"], "expected": "1.99", "digits": 2, "line_digits": 2},
            )
            assert not trial.is_error, trial.content
            assert trial.structured_content["matches"]
            invalid = await conn.call_tool(
                "bonus_simulate", dict(amount="1000", rates={"A": "25"}, digits=2)
            )
            assert invalid.is_error and "25%" in invalid.content[0].text
            case = await conn.call_tool(
                "bonus_create_case",
                dict(
                    request_id="test-" + mode,
                    name="MCP示例",
                    scenario="sales_commission",
                    period="2026-09",
                ),
            )
            assert not case.is_error, case.content
            cid = case.structured_content["case_id"]
            status = await conn.call_tool("bonus_status", dict(case_id=cid))
            assert status.structured_content["status"] == "NEEDS_MATERIALS"
            await full_case(conn, url.removesuffix("/internal/cases/mcp"), password, inputs, external=mode == "legacy")


def test_official_sdk_socket(tmp_path, monkeypatch):
    key = secrets.token_urlsafe(40)
    from bonus_agent.llm import FakeLLM
    from tests.test_goal_award import Script, sources

    password = secrets.token_urlsafe(20)
    inputs = sources(tmp_path)
    script = Script("direct")

    def llm():
        primary = FakeLLM(script.chat, name="example-flash")
        primary.checker_llm = FakeLLM(script.chat, name="example-checker")
        return primary

    Store(tmp_path).users.add("ops", password, ["editor", "approver"])
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        monkeypatch.setenv("BONUS_PUBLIC_WEB_URL", f"http://127.0.0.1:{port}")
        app = create_app(tmp_path, llm, mcp_user="ops", mcp_token=key+"-calc", legacy_case_token=key)
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", ws="none")
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(200):
                if server.started:
                    break
                time.sleep(0.05)
            assert server.started
            for mode in ["auto", "legacy"]:
                asyncio.run(handshake(f"http://127.0.0.1:{port}/internal/cases/mcp", key, mode, password, inputs))
            assert script.calls.count("award/formula") == 2
        finally:
            server.should_exit = True
            thread.join(8)
        assert not thread.is_alive()
