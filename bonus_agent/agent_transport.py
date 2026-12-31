"""One-case worker's client for the stateless Streamable HTTP bonus tools.

The worker, not this transport, decides when to reconnect and reconcile unknown
write outcomes. No tool call is replayed here.
"""

from __future__ import annotations

import asyncio
from ipaddress import ip_address, ip_network
import math
import os
from urllib.parse import urlsplit


class TransportError(RuntimeError):
    def __init__(self, message: str, *, retryable: bool = False, tool_error: bool = False):
        super().__init__(message)
        self.retryable = retryable
        self.tool_error = tool_error


_PRIVATE_LAN = tuple(ip_network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def _endpoint(url: str, allow_lan: bool) -> str:
    # Validate and reassemble a literal address. Never resolve arbitrary DNS or
    # forward a credential to a URL supplied in an agent's materials.
    invalid = TransportError("请使用本机 /mcp 地址。内网模式需要显式开启，并使用私网 IP。")
    if not url.isascii() or not url.isprintable() or any(ch in url for ch in " @%\\?#"):
        raise invalid
    try:
        parts = urlsplit(url)
        port = parts.port
        host = parts.hostname
        address = ip_address("127.0.0.1" if host == "localhost" else host)
    except ValueError:
        raise invalid from None
    bridge = address.is_loopback and parts.path == "/internal/cases/mcp"
    if parts.scheme not in ("http", "https") or (parts.path != "/mcp" and not bridge) or port == 0:
        raise invalid
    if not address.is_loopback and not (allow_lan and any(address in net for net in _PRIVATE_LAN)):
        raise invalid
    literal = f"[{address}]" if address.version == 6 else str(address)
    return f"{parts.scheme}://{literal}{':' + str(port) if port else ''}{parts.path}"


class MCPTransport:
    """Use sequentially via 'async with'. Only a private loopback server may supply an ephemeral token."""

    def __init__(
        self,
        url: str = "http://127.0.0.1:18080/mcp",
        *,
        allow_lan: bool = False,
        timeout: float = 60.0,
        loopback_token: str | None = None,
    ):
        self.url = _endpoint(url, allow_lan)
        if not math.isfinite(timeout) or timeout <= 0:
            raise TransportError("MCP 超时时间需要为正数。")
        self.timeout = timeout
        name = "BONUS_CASE_BRIDGE_TOKEN" if self.url.endswith("/internal/cases/mcp") else "BONUS_MCP_TOKEN"
        if loopback_token is not None and (
            allow_lan or not self.url.startswith("http://127.0.0.1:") or name != "BONUS_MCP_TOKEN"
        ):
            raise TransportError("临时凭据只能用于本地计算工具。")
        token = loopback_token if loopback_token is not None else os.environ.get(name, "")
        if len(token) < 32 or not token.isascii() or not token.isprintable() or " " in token:
            raise TransportError(f"请在运行环境配置有效的 {name}。")
        self._token = token
        self._http = None
        self._status = None

    async def _check_response(self, response):
        # The SDK implements its own redirects, including same-origin 307/308.
        # Intercept them before it can issue a second request.
        self._status = response.status_code
        if self._status >= 300:
            # Drain small errors before closing the response. Aborting while the
            # loopback server is still writing may reset its Windows socket.
            # Never log, decode or follow content from an error response.
            try:
                consumed = 0
                async for part in response.aiter_raw():
                    consumed += len(part)
                    if consumed > 16384:
                        break
            finally:
                await response.aclose()
            raise TransportError("MCP 返回非成功 HTTP 状态。")

    async def __aenter__(self):
        try:
            import httpx2
            from mcp.client import Client
            from mcp.client.streamable_http import streamable_http_client
        except ImportError:
            raise TransportError("运行外部 Agent 需要安装项目的 mcp 依赖。") from None

        self._client = Client
        self._stream = streamable_http_client
        self._http = httpx2.AsyncClient(
            headers={"Authorization": "Bearer " + self._token},
            trust_env=False,
            follow_redirects=False,
            timeout=self.timeout,
            event_hooks={"response": [self._check_response]},
        )
        return self

    async def __aexit__(self, *exc):
        http, self._http = self._http, None
        await http.aclose()

    async def tools(self) -> list[dict]:
        """Discover the actual server schemas for a native tool-calling client."""
        if self._http is None:
            raise TransportError("请先连接 MCP。")
        async with asyncio.timeout(self.timeout):
            transport = self._stream(self.url, http_client=self._http, terminate_on_close=False)
            async with self._client(transport, read_timeout_seconds=self.timeout) as client:
                result = await client.list_tools()
                return [t.model_dump(by_alias=True,exclude_none=True,mode="json") for t in result.tools]

    async def call(self, name: str, /, **params) -> dict:
        if self._http is None:
            raise TransportError("请在 MCP 连接有效期间调用工具。")
        self._status = None
        try:
            # Keep HTTP connections pooled, but scope the SDK task group to a
            # single RPC so disconnects cannot cancel the agent's reasoning.
            async with asyncio.timeout(self.timeout):
                transport = self._stream(self.url, http_client=self._http, terminate_on_close=False)
                async with self._client(transport, read_timeout_seconds=self.timeout) as client:
                    result = await client.call_tool(name, params)
        except Exception:
            # SDK exceptions can contain protocol messages, filenames and URLs.
            status = self._status
            if status and 300 <= status < 500 and status not in {408, 429}:
                raise TransportError(f"MCP 请求被拒绝（HTTP {status}），请核对地址和访问权限。") from None
            raise TransportError("MCP 连接中断或超时，重连后请先核对案卷状态。", retryable=True) from None

        if result.is_error:
            message = next((item.text for item in result.content if getattr(item, "text", "")), "")
            safe = message.replace(self._token, "（令牌）")[:800]
            raise TransportError(safe or "MCP 工具未接受本次请求。", tool_error=True)
        if not isinstance(result.structured_content, dict):
            raise TransportError("MCP 工具未返回可核对的结构化结果，请检查服务版本。")
        return result.structured_content
