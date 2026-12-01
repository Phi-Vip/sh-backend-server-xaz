"""MCP Endpoint Server độc lập cho Tin tức, Kinh tế, Chứng khoán, Hàng hóa & Crypto (Port 8006)."""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from typing import Any, Dict, Optional

from aiohttp import WSMsgType, web

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
if CURRENT_DIR not in sys.path:
    sys.path.insert(0, CURRENT_DIR)

from config.sources import SERVER_NAME, SERVER_PORT, SERVER_VERSION
from core.cache import TTLCache
from core.circuit_breaker import CircuitBreakerRegistry
from core.http_client import ManagedHTTPClient
from tools import ToolRegistry
from tools.market_tool import register_market_tool
from tools.news_tool import register_news_tools

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("MarketNewsHub")


class HubRuntimeContext:
    """Chứa toàn bộ thành phần runtime dùng chung trong vòng đời ứng dụng."""

    def __init__(
        self,
        http_client: Optional[ManagedHTTPClient] = None,
        register_default_tools: bool = True,
    ) -> None:
        self.breaker = CircuitBreakerRegistry()
        self.cache = TTLCache()
        self.http_client = http_client or ManagedHTTPClient(breaker=self.breaker)
        self.registry = ToolRegistry()
        self.active_connections: int = 0
        self.started_at: float = time.time()
        if register_default_tools:
            market_service = register_market_tool(self.registry, self.http_client, self.cache)
            register_news_tools(self.registry, self.http_client, self.cache, market_service=market_service)


def _build_jsonrpc_response(msg_id: Any, result: Optional[Dict[str, Any]] = None, error: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    payload: Dict[str, Any] = {"jsonrpc": "2.0", "id": msg_id}
    if error is not None:
        payload["error"] = error
    else:
        payload["result"] = result if result is not None else {}
    return payload


async def _dispatch_jsonrpc(ctx: HubRuntimeContext, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    method = payload.get("method")
    msg_id = payload.get("id")
    params = payload.get("params") or {}

    if method == "initialize":
        client_info = params.get("clientInfo", {})
        logger.info(
            f"Bắt tay MCP Initialize từ: {client_info.get('name', 'Unknown')} "
            f"v{client_info.get('version', '')}"
        )
        return _build_jsonrpc_response(
            msg_id,
            result={
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        )

    if method == "notifications/initialized":
        return None

    if method == "ping":
        return _build_jsonrpc_response(msg_id, result={})

    if method == "tools/list":
        return _build_jsonrpc_response(msg_id, result={"tools": ctx.registry.list_tools()})

    if method == "tools/call":
        tool_name = params.get("name", "")
        arguments = params.get("arguments") or {}
        tool_result = await ctx.registry.call_tool(tool_name, arguments)
        return _build_jsonrpc_response(msg_id, result=tool_result)

    if msg_id is not None:
        return _build_jsonrpc_response(
            msg_id,
            error={"code": -32601, "message": f"Method not found: {method}"},
        )
    return None


RUNTIME_KEY = web.AppKey("runtime", HubRuntimeContext)


def create_app(ctx: Optional[HubRuntimeContext] = None) -> web.Application:
    """Khởi tạo aiohttp Application cho Port 8006."""
    runtime = ctx or HubRuntimeContext()
    app = web.Application()
    app[RUNTIME_KEY] = runtime

    async def health_handler(request: web.Request) -> web.Response:
        tools = runtime.registry.list_tools()
        return web.json_response(
            {
                "status": "ok",
                "service": "mcp_market_news_hub",
                "server_name": SERVER_NAME,
                "version": SERVER_VERSION,
                "port": SERVER_PORT,
                "uptime_sec": round(time.time() - runtime.started_at, 1),
                "tools_count": len(tools),
                "tools": [t["name"] for t in tools],
                "active_connections": runtime.active_connections,
                "cache": runtime.cache.stats(),
                "circuit_breakers": runtime.breaker.snapshot(),
            }
        )

    async def websocket_handler(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=30.0)
        await ws.prepare(request)
        runtime.active_connections += 1
        logger.info(f"Kết nối MCP mới từ {request.remote} (active={runtime.active_connections})")

        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    payload = json.loads(msg.data)
                except Exception as exc:
                    logger.warning(f"Payload không phải JSON hợp lệ: {exc}")
                    continue

                resp = await _dispatch_jsonrpc(runtime, payload)
                if resp is not None:
                    await ws.send_json(resp)
        finally:
            runtime.active_connections = max(0, runtime.active_connections - 1)
            logger.info(f"Đóng kết nối MCP từ {request.remote} (active={runtime.active_connections})")
        return ws

    async def on_cleanup(application: web.Application) -> None:
        await runtime.http_client.aclose()

    app.on_cleanup.append(on_cleanup)

    for route in ("/health", "/mcp_endpoint/health"):
        app.router.add_get(route, health_handler)

    for ws_route in (
        "/mcp_endpoint/mcp/",
        "/mcp_endpoint/mcp",
        "/mcp_endpoint/call/",
        "/mcp_endpoint/call",
        "/mcp/",
        "/mcp",
        "/call/",
        "/call",
    ):
        app.router.add_get(ws_route, websocket_handler)

    return app


def main() -> None:
    port = int(os.environ.get("MARKET_NEWS_MCP_PORT", SERVER_PORT))
    app = create_app()
    logger.info(f"Khởi động {SERVER_NAME} v{SERVER_VERSION} tại http://0.0.0.0:{port}")
    web.run_app(app, host="0.0.0.0", port=port, print=None)


if __name__ == "__main__":
    main()
