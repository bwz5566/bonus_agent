"""Network checks use an ephemeral loopback service, never an existing case."""

import asyncio
import secrets
import socket
import threading
import time

import pytest

pytest.importorskip("mcp.server")
import uvicorn
from fastapi import FastAPI
from fastapi.responses import RedirectResponse, Response

from bonus_agent.agent_transport import MCPTransport, TransportError
from bonus_agent.web import Store, create_app

pytestmark = [pytest.mark.verify, pytest.mark.reread, pytest.mark.evidence]


@pytest.mark.parametrize(
    "url",
    [
        "http://192.168.1.7:18081/mcp",
        "http://localhost:8080/mcp?secret=value",
        "http://127.0.0.1/mcp#secret",
        "https://localhost@example.test/mcp",
        "http://user:secret@127.0.0.1/mcp",
        "http://127.0.0.1:0/mcp",
        "http://127.0.0.1/mcp/other",
        "http://127.0.0.1:invalid/mcp",
        "http://127.0.0.1\\@192.168.5.7/mcp",
        "ftp://127.0.0.1/mcp",
    ],
)
def test_endpoint_restrictions(monkeypatch, url):
    monkeypatch.setenv("BONUS_MCP_TOKEN", secrets.token_urlsafe(40))
    with pytest.raises(TransportError) as err:
        MCPTransport(url)
    assert not err.value.retryable
    assert "secret" not in str(err.value)


def test_explicit_lan_is_private_only(monkeypatch):
    monkeypatch.setenv("BONUS_MCP_TOKEN", secrets.token_urlsafe(40))
    MCPTransport("http://192.168.5.7:18081/mcp", allow_lan=True)
    MCPTransport("http://localhost:18080/mcp")
    MCPTransport("http://[::1]:18080/mcp")
    for host in ["example.test", "8.8.8.8", "169.254.169.254", "0.0.0.0", "127.0.0.1.evil.net"]:
        with pytest.raises(TransportError):
            MCPTransport(f"http://{host}/mcp", allow_lan=True)
    for timeout in [0, -1, float("nan"), float("inf")]:
        with pytest.raises(TransportError):
            MCPTransport(timeout=timeout)


def test_token_required(monkeypatch):
    monkeypatch.delenv("BONUS_MCP_TOKEN", raising=False)
    with pytest.raises(TransportError, match="BONUS_MCP_TOKEN"):
        MCPTransport()
    monkeypatch.setenv("BONUS_MCP_TOKEN", "secret" * 8 + "\n")
    with pytest.raises(TransportError) as err:
        MCPTransport()
    assert "secret" not in str(err.value)


@pytest.fixture
def serve():
    servers = []

    def start(app):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", ws="none")
        )
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        servers.append((sock, server, thread))
        thread.start()
        for _ in range(200):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started
        return f"http://127.0.0.1:{port}/mcp"

    yield start
    for sock, server, thread in servers:
        server.should_exit = True
        thread.join(8)
        sock.close()
        assert not thread.is_alive()


def test_official_client_reconnect_and_errors(tmp_path, monkeypatch, serve):
    def no_models():
        pytest.fail("Material intake must not use an LLM")

    key = secrets.token_urlsafe(40)
    Store(tmp_path).users.add("ops", secrets.token_urlsafe(20), ["editor", "approver"])
    url = serve(create_app(tmp_path, no_models, mcp_user="ops", mcp_token=key+"-calc", legacy_case_token=key))
    url = url.removesuffix("/mcp") + "/internal/cases/mcp"
    monkeypatch.setenv("BONUS_CASE_BRIDGE_TOKEN", key)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")

    async def run():
        async with MCPTransport(url) as agent:
            out = await agent.call(
                "bonus_create_case",
                name="虚构传输验证",
                request_id="agent-transport-1",
                controller="external",
                scenario="sales_commission",
                period="2026-09",
            )
            assert out["status"] == "NEEDS_MATERIALS"
            with pytest.raises(TransportError) as err:
                await agent.call("bonus_simulate", amount="100", rates={"a": "25"}, digits=2)
            assert err.value.tool_error and not err.value.retryable
            assert "25%" in str(err.value)
        async with MCPTransport(url) as again:
            st = await again.call("bonus_status", case_id=out["case_id"])
            assert st["controller"] == "external"
            assert st["case_id"] == out["case_id"]
            assert st["task"] == {}
        wrong = secrets.token_urlsafe(40)
        monkeypatch.setenv("BONUS_CASE_BRIDGE_TOKEN", wrong)
        with pytest.raises(TransportError) as err:
            async with MCPTransport(url) as denied:
                await denied.call("bonus_status", case_id=out["case_id"])
        assert not err.value.retryable and not err.value.tool_error
        assert "401" in str(err.value)
        assert key not in str(err.value) and wrong not in str(err.value)

    asyncio.run(run())


@pytest.mark.parametrize("fault", ["redirect", "timeout", "busy"])
def test_no_redirect_or_replay(fault, monkeypatch, serve):
    app = FastAPI()
    requests = []
    monkeypatch.setenv("BONUS_MCP_TOKEN", secrets.token_urlsafe(40))

    @app.post("/mcp")
    async def mcp():
        requests.append("mcp")
        if fault == "redirect":
            return RedirectResponse("/other", status_code=307)
        if fault == "timeout":
            await asyncio.sleep(1)
        return Response("secret upstream error text", status_code=503)

    @app.post("/other")
    async def other():
        requests.append("other")
        return Response(status_code=500)

    url = serve(app)

    async def run():
        with pytest.raises(TransportError) as err:
            async with MCPTransport(url, timeout=0.3) as agent:
                await agent.call("bonus_status", case_id="000000000000")
        assert err.value.retryable == (fault != "redirect")
        assert not err.value.tool_error
        assert "secret" not in str(err.value)
        assert requests == ["mcp"]

    asyncio.run(run())
