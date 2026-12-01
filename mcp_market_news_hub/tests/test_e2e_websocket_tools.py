"""Kiểm thử tích hợp End-to-End cho MCP Port 8006 & UnifiedToolHandler (Giai đoạn 5)."""

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer

HUB_ROOT = Path(__file__).resolve().parent.parent
SERVER_ROOT = HUB_ROOT.parent / "main" / "xiaozhi-server"
if str(HUB_ROOT) not in sys.path:
    sys.path.insert(0, str(HUB_ROOT))

from core.http_client import ManagedHTTPClient
from main import HubRuntimeContext, create_app

SAMPLE_VTV_RSS = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel><item>
<title><![CDATA[THỜI SỰ SÁNG: GIÁ VÀNG VÀ BITCOIN BIẾN ĐỘNG]]></title>
<link>https://vtv.vn/bai-1.htm</link>
<description><![CDATA[Tin tức kinh tế xã hội nổi bật.]]></description>
<pubDate>Mon, 30 Nov 2026 08:30:00 +0700</pubDate>
</item></channel></rss>"""

SAMPLE_CAFEF_RSS = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel><item>
<title><![CDATA[Kinh tế vĩ mô quý 4 tăng trưởng tích cực]]></title>
<link>https://cafef.vn/bai-2.chn</link>
<description><![CDATA[Xuất khẩu và đầu tư công tăng trưởng tốt.]]></description>
<pubDate>Mon, 30 Nov 2026 09:15:00 +0700</pubDate>
</item></channel></rss>"""


def _mock_upstream_handler(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if "api.binance.com" in url:
        return httpx.Response(200, json={"symbol": "BTCUSDT", "lastPrice": "59500", "priceChangePercent": "1.2", "highPrice": "60000", "lowPrice": "58000"})
    if "api.coingecko.com" in url:
        return httpx.Response(200, json={"bitcoin": {"usd": 59500, "vnd": 1538000000, "usd_24h_change": 1.2}})
    if "vtv.vn/rss/" in url:
        return httpx.Response(200, text=SAMPLE_VTV_RSS)
    if "cafef.vn/" in url and ".rss" in url:
        return httpx.Response(200, text=SAMPLE_CAFEF_RSS)
    if "vnmarket_prices" in url:
        return httpx.Response(200, json={"data": [{"code": "VNINDEX", "close": 1652.64, "change": 5.2, "pctChange": 0.32, "advances": 180, "declines": 120, "accumulatedVal": 1e13, "date": "2026-11-30", "time": "15:00:00"}]})
    if "edge-api.pnj.io" in url:
        return httpx.Response(200, json={"data": [{"masp": "SJC", "tensp": "Vàng SJC", "giamua": 13120, "giaban": 13570}], "updateDate": "30/11/2026"})
    if "webgia.com/gia-xang-dau" in url:
        return httpx.Response(200, text="<h1>Giá xăng - Cập nhật lúc 15:00:00 30/11/2026</h1><table><tr><td>Xăng E10 RON 95 mức 3</td><td>19.050</td><td>19.430</td></tr></table>")
    if "BZ=F" in url:
        return httpx.Response(200, json={"chart": {"result": [{"meta": {"symbol": "BZ=F", "regularMarketPrice": 92.19, "chartPreviousClose": 90.8, "regularMarketTime": 1796031345}}]}})
    if "USDVND=X" in url:
        return httpx.Response(200, json={"chart": {"result": [{"meta": {"symbol": "USDVND=X", "regularMarketPrice": 25450, "regularMarketTime": 1796031345}}]}})
    if "webgia.com/ty-gia/vietcombank" in url:
        return httpx.Response(200, text="<h1>Tỷ giá - Cập nhật lúc 15:00:00 30/11/2026</h1><table><tr><td>USD</td><td>Đô Mỹ</td><td>25.620,00</td><td>25.650,00</td><td>26.030,00</td></tr></table>")
    return httpx.Response(200, json={})


@pytest.mark.asyncio
async def test_e2e_market_news_hub_websocket_all_3_tools():
    """Kiểm thử JSON-RPC WebSocket đầy đủ 3 tool trên aiohttp server của Port 8006."""
    ctx = HubRuntimeContext(http_client=ManagedHTTPClient(transport=httpx.MockTransport(_mock_upstream_handler)))
    app = create_app(ctx=ctx)

    async with TestClient(TestServer(app)) as client:
        health = await (await client.get("/health")).json()
        assert health["tools_count"] == 3
        assert set(health["tools"]) == {"vn_market_lookup", "vn_news_briefing", "vn_daily_digest"}

        async with client.ws_connect("/mcp_endpoint/mcp/?token=market_news_secret_token") as ws:
            await ws.send_json({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "XiaoZhi", "version": "1.0"}}})
            assert (await ws.receive_json())["id"] == 1

            await ws.send_json({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            tools = (await ws.receive_json())["result"]["tools"]
            assert [t["name"] for t in tools] == ["vn_market_lookup", "vn_news_briefing", "vn_daily_digest"]

            # Call 1: Bitcoin
            await ws.send_json({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "vn_market_lookup", "arguments": {"asset_type": "crypto", "symbol": "BTC"}}})
            res_btc = (await ws.receive_json())["result"]
            assert res_btc["isError"] is False
            assert "Bitcoin" in res_btc["content"][0]["text"]
            assert "BITCOIN" not in res_btc["content"][0]["text"]

            # Call 2: VTV news
            await ws.send_json({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "vn_news_briefing", "arguments": {"source": "vtv", "category": "home", "limit": 2}}})
            res_news = (await ws.receive_json())["result"]
            assert res_news["isError"] is False

            # Call 3: Daily digest
            await ws.send_json({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "vn_daily_digest", "arguments": {"focus": "all"}}})
            res_dig = (await ws.receive_json())["result"]
            assert res_dig["isError"] is False
            assert "Vn Index" in res_dig["content"][0]["text"]


_VOICE_CORE_CHILD_SCRIPT = """
import asyncio, json, sys, time
from unittest.mock import MagicMock

server_root, dead_url, sib_url, hub_url = sys.argv[1:5]
sys.path.insert(0, server_root)

from core.providers.tools.unified_tool_handler import UnifiedToolHandler
from core.providers.tools.mcp_endpoint.mcp_endpoint_handler import reset_endpoint_cooldowns

class FakeConn:
    def __init__(self, loop, endpoints):
        self.loop = loop
        self.config = {
            "mcp_endpoint": endpoints,
            "selected_module": {"Intent": "function_call"},
            "Intent": {"function_call": {"functions": []}},
            "plugins": {},
        }
        self.device_id = "esp32-e2e-8006"
        self.client_ip = "127.0.0.1"
        self.session_id = "e2e-session-8006"
        self.mcp_endpoint_client = None
        self.mcp_manager = None
        self.close_after_chat = False
        self.logger = MagicMock()
        self.func_handler = MagicMock()

async def main():
    reset_endpoint_cooldowns()
    loop = asyncio.get_running_loop()

    # Lần 1: 1 cổng chết + sibling + 8006 + device_mcp refresh giữa chừng
    c1 = FakeConn(loop, [dead_url, sib_url, hub_url])
    h1 = UnifiedToolHandler(c1)
    async def sim_device_mcp():
        await asyncio.sleep(0.05)
        h1.tool_manager.refresh_tools()
    await asyncio.gather(h1._initialize_mcp_endpoint(), sim_device_mcp())
    tools_run1 = sorted(f["function"]["name"] for f in h1.get_functions())
    call_res = await h1.handle_llm_function_call(
        c1, {"name": "vn_market_lookup", "id": "c1", "arguments": '{"asset_type":"crypto","symbol":"BTC"}'}
    )
    if c1.mcp_endpoint_client:
        await c1.mcp_endpoint_client.close()

    # Lần 2: kiểm tra Circuit Breaker skip cổng chết (< 500ms) và vẫn đủ 4 tool
    c2 = FakeConn(loop, [dead_url, sib_url, hub_url])
    h2 = UnifiedToolHandler(c2)
    t0 = time.monotonic()
    await h2._initialize_mcp_endpoint()
    run2_ms = (time.monotonic() - t0) * 1000
    tools_run2 = sorted(f["function"]["name"] for f in h2.get_functions())
    if c2.mcp_endpoint_client:
        await c2.mcp_endpoint_client.close()

    print("E2E_JSON:" + json.dumps({
        "tools_run1": tools_run1,
        "tools_run2": tools_run2,
        "run2_ms": round(run2_ms, 1),
        "call_result": str(call_res.result),
    }, ensure_ascii=False))

asyncio.run(main())
"""


@pytest.mark.asyncio
async def test_e2e_unified_tool_handler_isolation_with_8006_and_dead_sibling():
    """5.3: UnifiedToolHandler (subprocess thực) nối [cổng chết + sibling + Hub 8006] giữ đủ tool & cooldown nhanh."""
    hub_ctx = HubRuntimeContext(http_client=ManagedHTTPClient(transport=httpx.MockTransport(_mock_upstream_handler)))
    hub_server = TestServer(create_app(ctx=hub_ctx))

    sib_ctx = HubRuntimeContext(register_default_tools=False)
    sib_ctx.registry.register(
        name="smarthome_control",
        description="Sibling tool",
        input_schema={"type": "object", "properties": {}},
        handler=lambda _args: asyncio.sleep(0, result={"success": True, "voice_text": "OK"}),
    )
    sib_server = TestServer(create_app(ctx=sib_ctx))

    await asyncio.gather(hub_server.start_server(), sib_server.start_server())
    dead_url = "ws://127.0.0.1:59994/mcp_endpoint/mcp/?token=dead"
    sib_url = str(sib_server.make_url("/mcp_endpoint/mcp/?token=sib")).replace("http://", "ws://")
    hub_url = str(hub_server.make_url("/mcp_endpoint/mcp/?token=market_news_secret_token")).replace("http://", "ws://")

    try:
        proc = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-c", _VOICE_CORE_CHILD_SCRIPT, str(SERVER_ROOT), dead_url, sib_url, hub_url],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
        )
        assert proc.returncode == 0, f"Child failed: {proc.stderr}"
        json_line = next((ln for ln in proc.stdout.splitlines() if ln.startswith("E2E_JSON:")), "")
        assert json_line, f"Missing E2E_JSON in stdout: {proc.stdout}\n{proc.stderr}"
        payload = json.loads(json_line.removeprefix("E2E_JSON:"))

        expected = {"smarthome_control", "vn_market_lookup", "vn_news_briefing", "vn_daily_digest"}
        assert expected.issubset(set(payload["tools_run1"]))
        assert expected.issubset(set(payload["tools_run2"]))
        assert payload["run2_ms"] < 800.0
        assert "Bitcoin" in payload["call_result"]
    finally:
        await asyncio.gather(hub_server.close(), sib_server.close())
