"""Unit & Live Integration Test cho News RSS, Search & Daily Digest (Giai đoạn 4)."""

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
from providers.news_provider import deduplicate_articles, normalize_category_key, parse_rss_xml
from tools.news_tool import NewsBriefingService


SAMPLE_VTV_RSS = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0">
  <channel>
    <title>VTV.vn</title>
    <item>
      <title><![CDATA[THỜI SỰ SÁNG: GIÁ VÀNG VÀ BITCOIN BIẾN ĐỘNG MẠNH]]></title>
      <link>https://vtv.vn/kinh-te/bai-1.htm</link>
      <description><![CDATA[<a href="https://vtv.vn/x"><img src="https://vtv.vn/a.jpg"/></a>Giá vàng &amp; BITCOIN hôm nay tăng. Xem https://vtv.vn/chi-tiet-rat-dai]]></description>
      <pubDate>Mon, 30 Nov 2026 08:30:00 +0700</pubDate>
    </item>
    <item>
      <title><![CDATA[Bài viết thiếu ngày đăng nhưng vẫn hợp lệ]]></title>
      <link>https://vtv.vn/xa-hoi/bai-2.htm</link>
      <description><![CDATA[<p>Nội dung ngắn về đời sống xã hội &amp; giao thông đô thị.</p>]]></description>
    </item>
  </channel>
</rss>
"""

SAMPLE_CAFEF_RSS = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0">
  <channel>
    <title>CafeF.vn</title>
    <item>
      <title><![CDATA[Thời sự sáng: Giá vàng và Bitcoin biến động mạnh]]></title>
      <link>https://cafef.vn/vi-mo/trung-tieu-de.chn</link>
      <description><![CDATA[Bài trùng tiêu đề với VTV để kiểm thử deduplicate.]]></description>
      <pubDate>Mon, 30 Nov 2026 08:25:00 +0700</pubDate>
    </item>
    <item>
      <title><![CDATA[Kinh tế vĩ mô quý 4 tăng trưởng tích cực nhờ xuất khẩu]]></title>
      <link>https://cafef.vn/vi-mo/vi-mo-1.chn</link>
      <description><![CDATA[<b>SUNHOUSE</b> và nhiều doanh nghiệp xuất khẩu tăng đơn hàng sang thị trường Mỹ với doanh thu triệu USD.]]></description>
      <pubDate>Mon, 30 Nov 2026 09:15:00 +0700</pubDate>
    </item>
  </channel>
</rss>
"""

SAMPLE_GNEWS_RSS = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0">
  <channel>
    <item>
      <title>Cập nhật chính sách lãi suất mới nhất - CafeF</title>
      <link>https://news.google.com/rss/articles/abc123</link>
      <description><![CDATA[Phân tích lãi suất ngân hàng trong nước.]]></description>
      <pubDate>Mon, 30 Nov 2026 10:00:00 +0700</pubDate>
    </item>
  </channel>
</rss>
"""


def test_parse_rss_xml_cdata_entities_missing_date_and_dedup():
    """Unit test parser RSS xử lý CDATA, HTML entity, thiếu pubDate, khử ALL-CAPS và deduplicate."""
    assert normalize_category_key("Thời sự") == "thoi_su"
    assert normalize_category_key("Vĩ mô") == "vi_mo"

    vtv_items = parse_rss_xml(SAMPLE_VTV_RSS, source_name="vtv", limit=10)
    cafef_items = parse_rss_xml(SAMPLE_CAFEF_RSS, source_name="cafef", limit=10)

    assert len(vtv_items) == 2
    assert vtv_items[0]["published_ts"] > 0
    assert vtv_items[1]["published_ts"] == 0.0  # thiếu pubDate vẫn parse an toàn

    # Tiêu đề ALL-CAPS và mô tả phải sạch HTML/URL/ALL-CAPS
    assert "BITCOIN" not in vtv_items[0]["title"]
    assert "http" not in vtv_items[0]["summary"].lower()
    assert "<" not in vtv_items[0]["summary"]
    # cafef_items được sort mới nhất trước (09:15 đứng đầu -> index 0)
    assert "SUNHOUSE" not in cafef_items[0]["summary"] and "Sunhouse" in cafef_items[0]["summary"]
    assert "USD" not in cafef_items[0]["summary"] and "đô la Mỹ" in cafef_items[0]["summary"]

    # Gộp VTV + CafeF: bài trùng tiêu đề "Thời sự sáng: Giá vàng và Bitcoin biến động mạnh" chỉ giữ 1
    merged = deduplicate_articles(vtv_items + cafef_items, limit=10)
    assert len(merged) == 3
    assert "vĩ mô quý 4" in merged[0]["title"].lower()


@pytest.mark.asyncio
async def test_mock_news_briefing_search_fallback_detail_and_digest():
    """Unit test vn_news_briefing (include_detail, Google News fallback) và vn_daily_digest."""
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "news.google.com" in url:
            return httpx.Response(200, text=SAMPLE_GNEWS_RSS)
        if "vtv.vn/rss/" in url:
            return httpx.Response(200, text=SAMPLE_VTV_RSS)
        if "cafef.vn/vi-mo-dau-tu.rss" in url or "cafef.vn/" in url and ".rss" in url:
            return httpx.Response(200, text=SAMPLE_CAFEF_RSS)
        if "vtv.vn/kinh-te/bai-1.htm" in url or "cafef.vn/vi-mo/vi-mo-1.chn" in url:
            return httpx.Response(
                200,
                text=(
                    "<html><body><article>"
                    "<p>Đây là đoạn văn chi tiết thứ nhất đủ dài hơn 45 ký tự để bộ trích lọc giữ lại.</p>"
                    "<p>Đây là đoạn văn thứ hai mô tả diễn biến thị trường trong ngày hôm nay rất rõ ràng.</p>"
                    "</article></body></html>"
                ),
            )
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
        if "api.binance.com" in url:
            return httpx.Response(200, json={"symbol": "BTCUSDT", "lastPrice": "59500", "priceChangePercent": "1.2", "highPrice": "60000", "lowPrice": "58000"})
        if "api.coingecko.com" in url:
            return httpx.Response(200, json={"bitcoin": {"usd": 59500, "vnd": 1538000000, "usd_24h_change": 1.2}})
        return httpx.Response(200, json={})

    client = ManagedHTTPClient(breaker=CircuitBreakerRegistry(), transport=httpx.MockTransport(handler))
    svc = NewsBriefingService(client, TTLCache())
    try:
        # 1. Lấy tin chi tiết (include_detail=True) & kiểm tra tên chuyên mục có dấu tiếng Việt
        res_news = await svc.execute_news({"source": "all", "category": "vi_mo", "limit": 3, "include_detail": True})
        assert res_news["success"] is True
        assert "Điểm tin kinh tế vĩ mô mới nhất:" in res_news["voice_text"]
        assert "Nội dung chính:" in res_news["voice_text"]
        assert "http" not in res_news["voice_text"].lower()

        res_world = await svc.execute_news({"source": "vtv", "category": "the_gioi", "limit": 2})
        assert res_world["success"] is True
        assert "Điểm tin thế giới mới nhất:" in res_world["voice_text"]

        # 2. Tìm kiếm từ khóa không có trong RSS -> kích hoạt Google News RSS fallback
        res_search = await svc.execute_news({"source": "cafef", "query": "lãi suất ngân hàng", "limit": 3})
        assert res_search["success"] is True
        assert res_search["search_mode"] == "online_search_fallback"
        assert "lãi suất" in res_search["voice_text"].lower()
        assert "- CafeF" not in res_search["articles"][0]["title"]

        # 3. Điểm tin tổng hợp vn_daily_digest
        res_digest = await svc.execute_digest({"focus": "all"})
        assert res_digest["success"] is True
        v = res_digest["voice_text"]
        assert "Thời sự Vtv" in v and "Kinh tế CafeF" in v
        assert "Vn Index" in v and "Bitcoin" in v and "E10" in v
        assert "BITCOIN" not in v and "USD" not in v and "http" not in v.lower()
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_phase4_live_news_and_digest_under_3s():
    """Live integration test GĐ4 tới VTV.vn, CafeF.vn, Google News RSS & Daily Digest (< 3.0s)."""
    client = ManagedHTTPClient(breaker=CircuitBreakerRegistry(), timeout_sec=2.5)
    svc = NewsBriefingService(client, TTLCache())
    try:
        for args in (
            {"source": "vtv", "category": "the_gioi", "limit": 4},
            {"source": "vtv", "category": "doi_song", "limit": 4},
            {"source": "vtv", "category": "home", "limit": 4},
            {"source": "cafef", "category": "vi_mo", "limit": 4},
            {"source": "all", "query": "kinh tế", "limit": 3},
        ):
            res = await svc.execute_news(args)
            assert res["success"] is True, f"News failed for {args}: {res}"
            assert 1 <= len(res["articles"]) <= 4
            assert "http" not in res["voice_text"].lower()
            assert "BITCOIN" not in res["voice_text"]

        t0 = time.monotonic()
        digest = await svc.execute_digest({"focus": "all"})
        elapsed_ms = (time.monotonic() - t0) * 1000
        assert digest["success"] is True
        assert "http" not in digest["voice_text"].lower()
        assert elapsed_ms < 3000.0, f"vn_daily_digest took {elapsed_ms:.0f}ms (>= 3000ms)"
    finally:
        await client.aclose()
