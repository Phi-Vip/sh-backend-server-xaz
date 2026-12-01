"""Unit & Live Integration Test cho Market Providers & vn_market_lookup (Giai đoạn 3)."""

import sys
import time
from pathlib import Path

import httpx
import pytest

HUB_ROOT = Path(__file__).resolve().parent.parent
if str(HUB_ROOT) not in sys.path:
    sys.path.insert(0, str(HUB_ROOT))

from core.cache import TTLCache
from core.circuit_breaker import CircuitBreakerRegistry
from core.http_client import ManagedHTTPClient
from tools import ToolRegistry
from tools.market_tool import (
    MarketLookupService,
    compute_world_gold_vn_comparison,
    register_market_tool,
)


def _assert_no_forbidden_all_caps(voice_text: str) -> None:
    """Đảm bảo không có từ ALL-CAPS gây đánh vần trên VieNeuTTS."""
    for forbidden in ("BITCOIN", "ETHEREUM", "SOLANA", "VNINDEX", "VN-INDEX", "USD", "VND", "BRENT", "VIETCOMBANK"):
        assert forbidden not in voice_text, f"Found ALL-CAPS '{forbidden}' in: {voice_text}"
    assert "<" not in voice_text and "http" not in voice_text.lower()


def _make_mock_service(mock_fn):
    breaker = CircuitBreakerRegistry(threshold=3, cooldown_sec=30.0)
    cache = TTLCache()
    client = ManagedHTTPClient(breaker=breaker, timeout_sec=2.0, transport=httpx.MockTransport(mock_fn))
    registry = ToolRegistry()
    service = register_market_tool(registry, client, cache)
    return service, client


@pytest.mark.asyncio
async def test_mock_all_market_assets_stt_aliases_and_fallbacks():
    """Unit test toàn bộ asset_type, STT alias tiếng Việt, vùng giá xăng, mã rác và fallback."""
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "api.binance.com" in url:
            if "ETHUSDT" in url:
                return httpx.Response(200, json={"symbol": "ETHUSDT", "lastPrice": "3200.5", "priceChangePercent": "2.4", "highPrice": "3300", "lowPrice": "3100"})
            if "SOLUSDT" in url:
                return httpx.Response(200, json={"symbol": "SOLUSDT", "lastPrice": "185.2", "priceChangePercent": "-1.2", "highPrice": "190", "lowPrice": "180"})
            return httpx.Response(200, json={"symbol": "BTCUSDT", "lastPrice": "59500.0", "priceChangePercent": "1.35", "highPrice": "60000", "lowPrice": "58000"})
        if "api.coingecko.com" in url:
            return httpx.Response(200, json={"bitcoin": {"usd": 59500, "vnd": 1538000000, "usd_24h_change": 1.35}, "ethereum": {"usd": 3200, "vnd": 82000000}, "solana": {"usd": 185, "vnd": 4750000}})
        if "scanner.tradingview.com" in url:
            body_text = request.content.decode("utf-8", errors="ignore")
            if "NYMEX:CL1!" in body_text:
                return httpx.Response(200, json={"data": [{"s": "NYMEX:CL1!", "d": ["CL1!", 83.86, 1.77, 1.46]}]})
            return httpx.Response(200, json={"data": [{"s": "ICEEUR:BRN1!", "d": ["BRN1!", 91.95, 1.67, 1.51]}]})
        if "BZ=F" in url:
            return httpx.Response(200, json={"chart": {"result": [{"meta": {"symbol": "BZ=F", "regularMarketPrice": 89.42, "chartPreviousClose": 88.20, "regularMarketChangePercent": 1.38, "regularMarketTime": 1796031345}}]}})
        if "CL=F" in url:
            return httpx.Response(200, json={"chart": {"result": [{"meta": {"symbol": "CL=F", "regularMarketPrice": 83.61, "chartPreviousClose": 83.08, "regularMarketChangePercent": 0.64, "regularMarketTime": 1796031345}}]}})
        if "GC=F" in url:
            return httpx.Response(200, json={"chart": {"result": [{"meta": {"symbol": "GC=F", "regularMarketPrice": 3651.4, "chartPreviousClose": 3656.6, "regularMarketChangePercent": -0.14, "regularMarketTime": 1796031345}}]}})
        if "SI=F" in url:
            return httpx.Response(200, json={"chart": {"result": [{"meta": {"symbol": "SI=F", "regularMarketPrice": 42.35, "chartPreviousClose": 41.9, "regularMarketChangePercent": 1.07, "regularMarketTime": 1796031345}}]}})
        if "USDVND=X" in url:
            return httpx.Response(200, json={"chart": {"result": [{"meta": {"symbol": "USDVND=X", "regularMarketPrice": 25450.0, "regularMarketTime": 1796031345}}]}})
        if "webgia.com/ty-gia/vietcombank" in url:
            return httpx.Response(200, text="<h1>Tỷ giá ngoại tệ Vietcombank - Cập nhật lúc 15:40:06 30/11/2026</h1><table><tr><td>USD</td><td>Đô Mỹ</td><td>25.620,00</td><td>25.650,00</td><td>26.030,00</td></tr></table>")
        if "webgia.com/gia-xang-dau" in url:
            return httpx.Response(200, text="<h1>Giá bán lẻ xăng dầu Petrolimex hôm nay - Cập nhật lúc 15:00:26 30/11/2026</h1><table><tr><td>Xăng E10 RON 95 mức 5</td><td>21.050</td><td>21.470</td></tr><tr><td>Xăng E5 RON 92 mức 2</td><td>18.390</td><td>18.750</td></tr></table>")
        if "edge-api.pnj.io" in url:
            return httpx.Response(200, json={"data": [{"masp": "SJC", "tensp": "Vàng miếng SJC", "giamua": 13120, "giaban": 13570}, {"masp": "N24K", "tensp": "Nhẫn Trơn PNJ 999.9", "giamua": 12750, "giaban": 13370}], "updateDate": "30/11/2026 15:00:00"})
        if "vnmarket_prices" in url:
            return httpx.Response(200, json={"data": [{"code": "VNINDEX", "close": 1652.64, "change": 5.25, "pctChange": 0.32, "advances": 180, "declines": 129, "accumulatedVal": 10771920964040.0, "date": "2026-11-30", "time": "15:00:00"}]})
        if "stock_prices" in url and "code:HPG" in url:
            return httpx.Response(200, json={"data": [{"code": "HPG", "floor": "HOSE", "close": 27.5, "change": 0.5, "pctChange": 1.85, "nmVolume": 22000000, "basicPrice": 27.0, "ceilingPrice": 28.85, "floorPrice": 25.15, "date": "2026-11-30", "time": "14:45:00"}]})
        if "stock_prices" in url and "code:VCB" in url:
            return httpx.Response(200, json={"data": [{"code": "VCB", "floor": "HOSE", "close": 91.2, "change": -0.3, "pctChange": -0.33, "nmVolume": 1500000, "basicPrice": 91.5, "ceilingPrice": 97.9, "floorPrice": 85.1, "date": "2026-11-30", "time": "14:45:00"}]})
        return httpx.Response(200, json={"data": []})

    svc, client = _make_mock_service(handler)
    try:
        # 1. STT Alias cho cổ phiếu VN & Crypto
        res_hpg = await svc.execute({"asset_type": "stock", "symbol": "Hòa Phát"})
        assert res_hpg["success"] is True and res_hpg["symbol"] == "HPG" and res_hpg["price_vnd"] == 27500
        _assert_no_forbidden_all_caps(res_hpg["voice_text"])

        res_vcb = await svc.execute({"asset_type": "stock", "symbol": "Vờ Cờ Bê"})
        assert res_vcb["success"] is True and res_vcb["symbol"] == "VCB"

        # 2. Mã rác phải báo lỗi rõ ràng
        res_bad = await svc.execute({"asset_type": "stock", "symbol": "XYZ999"})
        assert res_bad["success"] is False

        # 3. Crypto BTC / ETH / SOL
        for sym, expected_name in (("Bít coi", "Bitcoin"), ("ETH", "Ethereum"), ("Sô la na", "Solana")):
            r_c = await svc.execute({"asset_type": "crypto", "symbol": sym})
            assert r_c["success"] is True and expected_name in r_c["voice_text"]
            _assert_no_forbidden_all_caps(r_c["voice_text"])

        # 4. Hàng hóa thế giới & Tỷ giá USD/VND
        for atype, sym_key in (("oil_brent", "OIL_BRENT"), ("oil_wti", "OIL_WTI"), ("world_gold", "WORLD_GOLD"), ("silver", "WORLD_SILVER"), ("forex", "USD_VND")):
            r_g = await svc.execute({"asset_type": atype})
            assert r_g["success"] is True and r_g["symbol"] == sym_key
            _assert_no_forbidden_all_caps(r_g["voice_text"])
            if atype == "oil_brent":
                assert r_g["source"] == "tradingview" and r_g["price"] == 91.95
                assert "91,95" in r_g["voice_text"] and "83,86" in r_g["voice_text"]
                assert "Brent" in r_g["voice_text"] and "WTI" in r_g["voice_text"]
                assert r_g["pair"]["wti"]["price"] == 83.86
            if atype == "oil_wti":
                assert r_g["source"] == "tradingview" and r_g["price"] == 83.86
                assert "91,95" in r_g["voice_text"] and "83,86" in r_g["voice_text"]
                assert r_g["pair"]["brent"]["price"] == 91.95
            if atype == "world_gold":
                assert "vn_comparison" in r_g
                assert r_g["vn_comparison"]["converted_million"] > 100
                assert "triệu đồng" in r_g["voice_text"]
                assert "thấp hơn vàng miếng SJC" in r_g["voice_text"]

        # Kiểm tra alias sửa lỗi STT đồng âm tiếng Việt: "giá giàu thế giới" -> trả đủ cả Brent & WTI
        r_oil_homophone = await svc.execute({"asset_type": "stock", "symbol": "giá giàu thế giới"})
        assert r_oil_homophone["success"] is True and r_oil_homophone["symbol"] == "OIL_BRENT"
        assert "91,95" in r_oil_homophone["voice_text"] and "83,86" in r_oil_homophone["voice_text"]
        r_wti_homophone = await svc.execute({"asset_type": "stock", "symbol": "voi kep ti"})
        assert r_wti_homophone["success"] is True and r_wti_homophone["symbol"] == "OIL_WTI"

        # 5. Vàng & Xăng VN (kiểm tra cả vùng 1 và vùng 2 sau cache hit)
        r_gold = await svc.execute({"asset_type": "gold"})
        assert r_gold["success"] is True and r_gold["sjc"]["sell_million"] == 135.7
        _assert_no_forbidden_all_caps(r_gold["voice_text"])

        r_fuel1 = await svc.execute({"asset_type": "fuel", "region_or_brand": "vung 1"})
        r_fuel2 = await svc.execute({"asset_type": "fuel", "region_or_brand": "vung 2"})
        r_fuel_e10 = await svc.execute({"asset_type": "fuel", "symbol": "E10"})
        assert r_fuel1["success"] is True and "21.050" in r_fuel1["voice_text"]
        assert r_fuel2["success"] is True and "21.470" in r_fuel2["voice_text"] and r_fuel2["cache_hit"] is True
        assert r_fuel_e10["success"] is True and "E10" in r_fuel_e10["voice_text"]

        # 6. Overview tổng hợp
        r_ov = await svc.execute({"asset_type": "overview"})
        assert r_ov["success"] is True and "e10" in r_ov["voice_text"].lower()
        _assert_no_forbidden_all_caps(r_ov["voice_text"])
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_phase3_live_market_lookup_end_to_end():
    """Live integration test kiểm chứng mạng thật cho đầy đủ mã thị trường GĐ3 (< 2.5s miss, < 15ms hit)."""
    breaker = CircuitBreakerRegistry()
    cache = TTLCache()
    client = ManagedHTTPClient(breaker=breaker, timeout_sec=2.5)
    svc = MarketLookupService(client, cache)

    cases = [
        {"asset_type": "index", "symbol": "VNINDEX"},
        {"asset_type": "stock", "symbol": "FPT"},
        {"asset_type": "stock", "symbol": "Hòa Phát"},
        {"asset_type": "gold"},
        {"asset_type": "fuel"},
        {"asset_type": "oil_brent"},
        {"asset_type": "oil_wti"},
        {"asset_type": "world_gold"},
        {"asset_type": "silver"},
        {"asset_type": "forex"},
        {"asset_type": "crypto", "symbol": "BTC"},
        {"asset_type": "crypto", "symbol": "ETH"},
        {"asset_type": "crypto", "symbol": "SOL"},
    ]

    try:
        for args in cases:
            t0 = time.monotonic()
            res = await svc.execute(args)
            miss_ms = (time.monotonic() - t0) * 1000
            assert res["success"] is True, f"Failed live case {args}: {res}"
            _assert_no_forbidden_all_caps(res["voice_text"])
            assert miss_ms < 2500.0, f"Too slow ({miss_ms:.0f}ms) for {args}"

            # Lần 2 phải hit cache cực nhanh (< 25ms)
            t1 = time.perf_counter()
            res2 = await svc.execute(args)
            hit_ms = (time.perf_counter() - t1) * 1000
            assert res2["cache_hit"] is True
            assert hit_ms < 25.0, f"Cache hit too slow ({hit_ms:.2f}ms) for {args}"
    finally:
        await client.aclose()


def test_compute_world_gold_vn_comparison_math():
    """Kiểm chứng công thức quy đổi chuẩn: 1 lượng = 37.5g / 31.1034768g (~1.20565 oz)."""
    comp = compute_world_gold_vn_comparison(3665.0, 26100.0, 135.3)
    assert comp["converted_million"] == pytest.approx(115.33, abs=0.05)
    assert comp["sjc_spread_million"] == pytest.approx(19.97, abs=0.05)
    assert compute_world_gold_vn_comparison(0, 26100.0) == {}
    assert compute_world_gold_vn_comparison(3665.0, None) == {}


@pytest.mark.asyncio
async def test_oil_falls_back_to_yahoo_when_tradingview_fails():
    """Khi TradingView Scanner lỗi HTTP 500, dầu Brent phải tự chuyển về nguồn dự phòng Yahoo Finance."""
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "scanner.tradingview.com" in url:
            return httpx.Response(500, text="upstream error")
        if "BZ=F" in url:
            return httpx.Response(200, json={"chart": {"result": [{"meta": {"symbol": "BZ=F", "regularMarketPrice": 91.50, "chartPreviousClose": 90.00, "regularMarketTime": 1796031345}}]}})
        return httpx.Response(404)

    svc, client = _make_mock_service(handler)
    try:
        res = await svc.execute({"asset_type": "oil_brent"})
        assert res["success"] is True
        assert res["source"] == "yahoo_finance"
        assert res["price"] == 91.50
    finally:
        await client.aclose()
