"""Bearer-only HTTP transport shared with the separate, opt-in historical worker."""

from contextlib import asynccontextmanager
import hmac

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.routing import Route

from bonus_agent.infra.atomic import storage_denial


def mount(app, server, token, authorize, *, path="/mcp", name="bonus-mcp", body_limit=6 * 1024**2):
    if not token or len(token) < 32 or not token.isascii() or not token.isprintable() or " " in token:
        raise ValueError("请为对应接口配置独立的随机访问令牌，至少 32 个无空格 ASCII 字符。")
    transport = server.streamable_http_app(
        streamable_http_path=path, stateless_http=True, json_response=True, max_request_body_size=body_limit
    )
    previous = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        async with previous(application) as state, transport.router.lifespan_context(transport):
            yield state

    class Endpoint:
        async def __call__(self, scope, receive, send):
            headers = Headers(scope=scope)
            auth = headers.getlist("authorization")
            if headers.getlist("origin"):
                return await JSONResponse({"error": "origin_denied"}, 403)(scope, receive, send)
            if len(auth) != 1 or not hmac.compare_digest(auth[0].encode(), ("Bearer " + token).encode()):
                return await JSONResponse(
                    {"error": "unauthorized"}, 401, headers={"WWW-Authenticate": "Bearer"}
                )(scope, receive, send)
            try:
                authorize()
            except PermissionError as exc:
                if storage_denial(exc):
                    return await JSONResponse({"error": "account_store_unavailable"}, 503)(
                        scope, receive, send
                    )
                return await JSONResponse({"error": "forbidden"}, 403)(scope, receive, send)
            await transport(scope, receive, send)

    app.router.lifespan_context = lifespan
    app.router.routes.append(Route(path, Endpoint(), name=name))
