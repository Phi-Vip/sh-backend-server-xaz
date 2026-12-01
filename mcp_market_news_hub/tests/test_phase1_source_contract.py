"""Bài test kiểm chứng Contract & Khả dụng nguồn dữ liệu (Giai đoạn 1)."""

import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

import httpx
import pytest

HUB_ROOT = Path(__file__).resolve().parent.parent
if str(HUB_ROOT) not in sys.path:
    sys.path.insert(0, str(HUB_ROOT))

from config.sources import (
    CACHE_TTL_SECONDS,
    CAFEF_RSS_FEEDS,
    CRYPTO_ENDPOINTS,
    DEFAULT_HEADERS,
    GLOBAL_ASSET_SYMBOLS,
    GLOBAL_COMMODITY_ENDPOINTS,
    REQUIRED_SOURCE_GROUPS,
    SEARCH_RSS_TEMPLATES,
    VN_FUEL_ENDPOINTS,
    VN_GOLD_ENDPOINTS,
    VN_STOCK_ENDPOINTS,
    VOICE_ALIAS_MAP,
    VTV_RSS_FEEDS,
)


def test_source_contracts_complete_and_valid():
    """Đảm bảo mọi nhóm nguồn, TTL phân tầng và STT alias đều được cấu hình đầy đủ."""
    assert len(REQUIRED_SOURCE_GROUPS) == 8
    assert CACHE_TTL_SECONDS["fuel"] >= 1800
    assert CACHE_TTL_SECONDS["crypto"] <= 30
    assert CACHE_TTL_SECONDS["stock_in_hours"] <= 30

    # Đủ chuyên mục thời sự/chính trị/đời sống/thế giới/kinh tế và vĩ mô
    for key in ("home", "thoi_su", "chinh_tri", "xa_hoi", "doi_song", "the_gioi", "kinh_te"):
        assert key in VTV_RSS_FEEDS and VTV_RSS_FEEDS[key].startswith("https://vtv.vn/rss/")
    for key in ("home", "vi_mo", "chung_khoan", "tai_chinh"):
        assert key in CAFEF_RSS_FEEDS and CAFEF_RSS_FEEDS[key].startswith("https://cafef.vn/")

    # Đủ Crypto & Hàng hóa thế giới + FX theo yêu cầu
    for alias, target in (
        ("bit coi", "BTC"),
        ("ethereum", "ETH"),
        ("solana", "SOL"),
        ("dau brent", "OIL_BRENT"),
        ("dau wti", "OIL_WTI"),
        ("vang the gioi", "WORLD_GOLD"),
        ("bac the gioi", "WORLD_SILVER"),
        ("usd vnd", "USD_VND"),
        ("hoa phat", "HPG"),
    ):
        assert VOICE_ALIAS_MAP.get(alias) == target

    for key in ("OIL_BRENT", "OIL_WTI", "WORLD_GOLD", "WORLD_SILVER", "USD_VND"):
        assert key in GLOBAL_ASSET_SYMBOLS


def _validate_rss(resp: httpx.Response) -> Tuple[bool, str]:
    root = ET.fromstring(resp.text)
    items = root.findall(".//item")
    if not items:
        return False, "No RSS items"
    first_title = items[0].findtext("title", "").strip()
    return bool(first_title), f"items={len(items)} top={first_title[:45]}"


def _validate_vndirect_stock(resp: httpx.Response) -> Tuple[bool, str]:
    data = resp.json().get("data", [])
    if not data:
        return False, "Empty VNDirect data"
    row = data[0]
    return ("close" in row and "date" in row), f"code={row.get('code')} close={row.get('close')} date={row.get('date')}"


def _validate_pnj_gold(resp: httpx.Response) -> Tuple[bool, str]:
    payload = resp.json()
    items = payload.get("data", [])
    sjc = next((x for x in items if x.get("masp") == "SJC"), None)
    return bool(sjc and payload.get("updateDate")), (
        f"SJC buy={sjc.get('giamua')} sell={sjc.get('giaban')} at={payload.get('updateDate')}"
        if sjc
        else "Missing SJC"
    )


def _validate_webgia_table(keyword: str) -> Callable[[httpx.Response], Tuple[bool, str]]:
    def _check(resp: httpx.Response) -> Tuple[bool, str]:
        ok = keyword.lower() in resp.text.lower() and "cập nhật" in resp.text.lower()
        return ok, f"matched={keyword} len={len(resp.text)}"
    return _check


def _validate_binance_batch(resp: httpx.Response) -> Tuple[bool, str]:
    rows = resp.json()
    symbols = {r.get("symbol"): r.get("lastPrice") for r in rows if isinstance(r, dict)}
    ok = all(p in symbols for p in ("BTCUSDT", "ETHUSDT", "SOLUSDT"))
    return ok, f"prices={symbols}"


def _validate_yahoo_chart(resp: httpx.Response) -> Tuple[bool, str]:
    meta = resp.json()["chart"]["result"][0]["meta"]
    price = meta.get("regularMarketPrice")
    return price is not None, f"symbol={meta.get('symbol')} price={price} {meta.get('currency')}"


@pytest.mark.parametrize(
    "group_name,url,validator",
    [
        ("vtv_rss_home", VTV_RSS_FEEDS["home"], _validate_rss),
        ("vtv_rss_world", VTV_RSS_FEEDS["the_gioi"], _validate_rss),
        ("cafef_rss_macro", CAFEF_RSS_FEEDS["vi_mo"], _validate_rss),
        ("cafef_rss_stock", CAFEF_RSS_FEEDS["chung_khoan"], _validate_rss),
        ("vn_stock_fpt", VN_STOCK_ENDPOINTS["vndirect_stock"].format(symbol="FPT"), _validate_vndirect_stock),
        ("vn_index", VN_STOCK_ENDPOINTS["vndirect_index"].format(symbol="VNINDEX"), _validate_vndirect_stock),
        ("vn_gold_pnj", VN_GOLD_ENDPOINTS["pnj_json"], _validate_pnj_gold),
        ("vn_fuel_webgia", VN_FUEL_ENDPOINTS["webgia_petrolimex"], _validate_webgia_table("RON 95")),
        (
            "crypto_binance",
            CRYPTO_ENDPOINTS["binance_batch"].format(pairs_json='["BTCUSDT","ETHUSDT","SOLUSDT"]'),
            _validate_binance_batch,
        ),
        (
            "global_brent",
            GLOBAL_COMMODITY_ENDPOINTS["yahoo_chart"].format(symbol=GLOBAL_ASSET_SYMBOLS["OIL_BRENT"]["yahoo"]),
            _validate_yahoo_chart,
        ),
        (
            "global_wti",
            GLOBAL_COMMODITY_ENDPOINTS["yahoo_chart"].format(symbol=GLOBAL_ASSET_SYMBOLS["OIL_WTI"]["yahoo"]),
            _validate_yahoo_chart,
        ),
        (
            "global_gold",
            GLOBAL_COMMODITY_ENDPOINTS["yahoo_chart"].format(symbol=GLOBAL_ASSET_SYMBOLS["WORLD_GOLD"]["yahoo"]),
            _validate_yahoo_chart,
        ),
        (
            "global_silver",
            GLOBAL_COMMODITY_ENDPOINTS["yahoo_chart"].format(symbol=GLOBAL_ASSET_SYMBOLS["WORLD_SILVER"]["yahoo"]),
            _validate_yahoo_chart,
        ),
        (
            "fx_usdvnd",
            GLOBAL_COMMODITY_ENDPOINTS["yahoo_chart"].format(symbol=GLOBAL_ASSET_SYMBOLS["USD_VND"]["yahoo"]),
            _validate_yahoo_chart,
        ),
        ("search_vtv_rss", SEARCH_RSS_TEMPLATES["vtv"].format(query="th%E1%BB%9Di+s%E1%BB%B1"), _validate_rss),
    ],
)
def test_phase1_live_endpoints_reachable_under_2s(group_name: str, url: str, validator: Callable[[httpx.Response], Tuple[bool, str]]):
    """Tiêu chí PASS GĐ1: Mọi nguồn chính trả HTTP 200, độ trễ < 2.0s và parse được dữ liệu + mốc thời gian."""
    t0 = time.monotonic()
    resp = httpx.get(url, timeout=2.0, follow_redirects=True, headers=DEFAULT_HEADERS)
    elapsed_ms = (time.monotonic() - t0) * 1000
    assert resp.status_code == 200, f"[{group_name}] HTTP {resp.status_code}"
    ok, info = validator(resp)
    assert ok, f"[{group_name}] Parse failed: {info}"
    assert elapsed_ms < 2000.0, f"[{group_name}] Latency {elapsed_ms:.0f}ms >= 2000ms ({info})"
