"""Unit & Integration Test cho Core Runtime Port 8006 (Giai đoạn 2)."""

import asyncio
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer

HUB_ROOT = Path(__file__).resolve().parent.parent
if str(HUB_ROOT) not in sys.path:
    sys.path.insert(0, str(HUB_ROOT))

from core.cache import TTLCache, get_vn_stock_ttl
from core.circuit_breaker import CircuitBreakerRegistry, CircuitOpenError
from core.http_client import ManagedHTTPClient
from core.tts_formatter import (
    format_usd_number,
    format_vi_decimal,
    format_vnd_number,
    normalize_for_tts,
)
from main import HubRuntimeContext, create_app

VN_TZ = timezone(timedelta(hours=7))


@pytest.mark.asyncio
async def test_ttl_cache_single_flight_and_dynamic_stock_ttl():
    """2.1: 10 coroutine gọi trùng key lúc cache miss -> loader chỉ chạy ĐÚNG 1 lần."""
    cache = TTLCache()
    call_count = 0

    async def slow_loader():
        nonlocal call_count
        call_count += 1
        await asyncio.sleep(0.05)
        return {"btc": 59500}

    results = await asyncio.gather(*[cache.get_or_load("btc_key", 10.0, slow_loader) for _ in range(10)])
    assert call_count == 1
    assert all(res[0] == {"btc": 59500} for res in results)
    assert cache.misses == 1
    assert cache.coalesced == 9

    # Lần gọi tiếp theo hit cache trực tiếp
    val, hit = await cache.get_or_load("btc_key", 10.0, slow_loader)
    assert hit is True
    assert val == {"btc": 59500}
    assert call_count == 1

    # TTL động giờ giao dịch vs ngoài giờ
    in_session = datetime(2026, 11, 30, 10, 30, tzinfo=VN_TZ)  # Thứ 2 10:30
    off_hours = datetime(2026, 11, 30, 20, 0, tzinfo=VN_TZ)    # Thứ 2 20:00
    weekend = datetime(2026, 11, 29, 10, 30, tzinfo=VN_TZ)     # Chủ nhật
    assert get_vn_stock_ttl(in_session) == 20
    assert get_vn_stock_ttl(off_hours) == 600
    assert get_vn_stock_ttl(weekend) == 600


@pytest.mark.asyncio
async def test_circuit_breaker_opens_and_recovers():
    """2.2 & 2.3: Nguồn lỗi 3 lần -> OPEN -> lần 4 fail-fast < 5ms không chạm HTTP transport."""
    breaker = CircuitBreakerRegistry(threshold=3, cooldown_sec=1.0)
    transport_hits = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal transport_hits
        transport_hits += 1
        if "binance" in str(request.url):
            return httpx.Response(200, json={"symbol": "BTCUSDT", "lastPrice": "60000"})
        if "recover" in str(request.url):
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(503, text="Upstream Down")

    client = ManagedHTTPClient(
        breaker=breaker,
        timeout_sec=1.0,
        transport=httpx.MockTransport(handler),
    )

    try:
        for _ in range(3):
            with pytest.raises(httpx.HTTPStatusError):
                await client.get_text("https://example.com/cafef", source="cafef")

        assert transport_hits == 3
        assert breaker.snapshot()["cafef"]["state"] == "OPEN"

        # Lần thứ 4 phải bị chặn tức thì (< 5ms) và không gọi transport
        t0 = time.monotonic()
        with pytest.raises(CircuitOpenError):
            await client.get_text("https://example.com/cafef", source="cafef")
        elapsed_ms = (time.monotonic() - t0) * 1000
        assert elapsed_ms < 5.0
        assert transport_hits == 3

        # Nguồn khác (binance) hoàn toàn cô lập, vẫn hoạt động bình thường
        btc = await client.get_json("https://example.com/binance", source="binance")
        assert btc["symbol"] == "BTCUSDT"

        # Sau thời gian cooldown, nguồn cafef tự phục hồi từ OPEN -> HALF_OPEN -> CLOSED
        await asyncio.sleep(1.05)
        recovered = await client.get_json("https://example.com/cafef-recover", source="cafef")
        assert recovered == {"ok": True}
        assert breaker.snapshot()["cafef"]["state"] == "CLOSED"
    finally:
        await client.aclose()


def test_tts_formatter_eliminates_all_caps_html_and_urls():
    """2.4: Chống ALL-CAPS gây đánh vần VieNeuTTS, loại bỏ HTML và URL dài."""
    raw = (
        "<p>CẬP NHẬT THỊ TRƯỜNG: <b>BITCOIN</b> tăng mạnh 2%, "
        "SUNHOUSE và VIETCOMBANK cùng VN-INDEX tăng, giá dầu BRENT đạt 85 USD. "
        "Xem tại https://cafef.vn/bai-viet-rat-dai.chn</p>"
    )
    out = normalize_for_tts(raw)

    assert "<" not in out and ">" not in out
    assert "http" not in out.lower()
    for forbidden_caps in ("BITCOIN", "SUNHOUSE", "VIETCOMBANK", "VN-INDEX", "BRENT", "USD"):
        assert forbidden_caps not in out

    assert "Bitcoin" in out
    assert "Sunhouse" in out
    assert "Vietcombank" in out
    assert "Vn Index" in out
    assert "Brent" in out
    assert "đô la Mỹ" in out

    # Tiêu đề RSS bị viết hoa toàn bộ phải hạ chữ thường tự nhiên
    shouty = "GIÁ VÀNG SJC VÀ GIÁ XĂNG DẦU HÔM NAY TĂNG MẠNH"
    norm_shouty = normalize_for_tts(shouty)
    assert "GIÁ" not in norm_shouty and "VÀNG" not in norm_shouty
    assert norm_shouty.startswith("Giá vàng")

    assert format_vnd_number(25650) == "25.650 đồng"
    assert format_usd_number(59500) == "59.500 đô la Mỹ"
    assert format_usd_number(75.4) == "75,40 đô la Mỹ"
    assert format_vi_decimal(3671.90, 2) == "3.671,90"


@pytest.mark.asyncio
async def test_websocket_jsonrpc_handshake_and_health_endpoint():
    """2.5: Kiểm thử server aiohttp Port 8006 (/health + WebSocket JSON-RPC 2.0)."""
    ctx = HubRuntimeContext(register_default_tools=False)

    async def echo_tool(args):
        text = normalize_for_tts(f"BITCOIN đang ở mức {args.get('price', 60000)} USD")
        return {"success": True, "voice_text": text, "raw": args}

    ctx.registry.register(
        name="echo_market_probe",
        description="Probe tool cho giai đoạn 2",
        input_schema={"type": "object", "properties": {"price": {"type": "number"}}},
        handler=echo_tool,
    )

    app = create_app(ctx=ctx)
    async with TestClient(TestServer(app)) as client:
        # 1. HTTP /health
        health_resp = await client.get("/health")
        assert health_resp.status == 200
        health_data = await health_resp.json()
        assert health_data["status"] == "ok"
        assert health_data["tools_count"] == 1
        assert "echo_market_probe" in health_data["tools"]

        # 2. WebSocket MCP handshake & tools/call
        async with client.ws_connect("/mcp_endpoint/mcp/?token=test") as ws:
            await ws.send_json(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"clientInfo": {"name": "PyTestClient", "version": "1.0"}},
                }
            )
            init_msg = await ws.receive_json()
            assert init_msg["id"] == 1
            assert init_msg["result"]["serverInfo"]["name"] == "VN-Market-News-MCP-Hub"

            await ws.send_json({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
            await ws.send_json({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            list_msg = await ws.receive_json()
            assert list_msg["id"] == 2
            assert list_msg["result"]["tools"][0]["name"] == "echo_market_probe"

            await ws.send_json(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "echo_market_probe", "arguments": {"price": 59500}},
                }
            )
            call_msg = await ws.receive_json()
            assert call_msg["id"] == 3
            assert call_msg["result"]["isError"] is False
            voice_out = call_msg["result"]["content"][0]["text"]
            assert "BITCOIN" not in voice_out and "USD" not in voice_out
            assert "Bitcoin" in voice_out and "đô la Mỹ" in voice_out
