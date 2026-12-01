"""Provider tra cứu giá Crypto thời gian thực (Bitcoin, Ethereum, Solana, ...)."""

from __future__ import annotations

import json
import logging
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from config.sources import (
    CACHE_TTL_SECONDS,
    CRYPTO_ENDPOINTS,
    CRYPTO_SYMBOL_MAP,
    GLOBAL_ASSET_SYMBOLS,
    GLOBAL_COMMODITY_ENDPOINTS,
)
from core.cache import TTLCache
from core.http_client import ManagedHTTPClient
from core.tts_formatter import format_usd_number, format_vnd_number, normalize_for_tts

logger = logging.getLogger("CryptoProvider")
VN_TZ = timezone(timedelta(hours=7))


def _format_change_vi(pct: Optional[float]) -> str:
    if pct is None:
        return ""
    if pct > 0:
        return f"tăng {pct:.2f}% trong 24 giờ"
    if pct < 0:
        return f"giảm {abs(pct):.2f}% trong 24 giờ"
    return "đi ngang 0% trong 24 giờ"


class CryptoProvider:
    """Tra cứu giá Crypto từ Binance (Primary) và CoinGecko (Fallback + tỷ giá VND)."""

    def __init__(self, http_client: ManagedHTTPClient, cache: TTLCache) -> None:
        self.http = http_client
        self.cache = cache

    async def _fetch_usd_vnd_rate(self) -> Optional[float]:
        """Lấy nhanh tỷ giá USD/VND làm dự phòng quy đổi khi CoinGecko gặp giới hạn."""
        url = GLOBAL_COMMODITY_ENDPOINTS["yahoo_chart"].format(symbol=GLOBAL_ASSET_SYMBOLS["USD_VND"]["yahoo"])
        try:
            data = await self.http.get_json(url, source="yahoo_finance")
            price = data["chart"]["result"][0]["meta"].get("regularMarketPrice")
            return float(price) if price is not None else None
        except Exception:
            return None

    async def _load_crypto_snapshot(self, symbol: str) -> Dict[str, Any]:
        sym = symbol.upper().strip()
        meta = CRYPTO_SYMBOL_MAP.get(
            sym,
            {"binance": f"{sym}USDT", "coingecko": sym.lower(), "name_vi": sym.capitalize()},
        )
        name_vi = meta["name_vi"]
        pair = meta["binance"]
        cg_id = meta["coingecko"]

        usd_price: Optional[float] = None
        vnd_price: Optional[float] = None
        change_24h: Optional[float] = None
        high_24h: Optional[float] = None
        low_24h: Optional[float] = None
        sources_used: List[str] = []

        # 1. Binance Ticker 24h (nhanh, chuẩn xác theo giây)
        try:
            url_bn = CRYPTO_ENDPOINTS["binance_ticker"].format(pair=urllib.parse.quote(pair))
            bn_data = await self.http.get_json(url_bn, source="binance")
            usd_price = float(bn_data["lastPrice"])
            change_24h = float(bn_data["priceChangePercent"])
            high_24h = float(bn_data["highPrice"])
            low_24h = float(bn_data["lowPrice"])
            sources_used.append("binance")
        except Exception as exc:
            logger.warning(f"Binance lỗi cho {sym}: {exc}")

        # 2. CoinGecko (cung cấp thêm giá VND trực tiếp hoặc làm fallback hoàn toàn cho USD)
        try:
            url_cg = CRYPTO_ENDPOINTS["coingecko_simple"].format(ids=urllib.parse.quote(cg_id))
            cg_data = await self.http.get_json(url_cg, source="coingecko")
            coin_obj = cg_data.get(cg_id, {})
            if isinstance(coin_obj, dict) and coin_obj:
                if usd_price is None and coin_obj.get("usd") is not None:
                    usd_price = float(coin_obj["usd"])
                if change_24h is None and coin_obj.get("usd_24h_change") is not None:
                    change_24h = float(coin_obj["usd_24h_change"])
                if coin_obj.get("vnd") is not None:
                    vnd_price = float(coin_obj["vnd"])
                sources_used.append("coingecko")
        except Exception as exc:
            logger.warning(f"CoinGecko lỗi cho {sym}: {exc}")

        # 3. Nếu Binance có USD nhưng CoinGecko lỗi, tự quy đổi VND qua tỷ giá USD/VND
        if usd_price is not None and vnd_price is None:
            fx = await self._fetch_usd_vnd_rate()
            if fx:
                vnd_price = usd_price * fx

        if usd_price is None:
            return {
                "success": False,
                "symbol": sym,
                "error": "CRYPTO_UNAVAILABLE",
                "voice_text": normalize_for_tts(
                    f"Hiện không thể lấy giá {name_vi} do các nguồn dữ liệu đang gián đoạn, bạn thử lại sau nhé."
                ),
            }

        now_str = datetime.now(VN_TZ).strftime("%H:%M ngày %d/%m/%Y")
        parts = [f"Giá {name_vi} hiện tại là {format_usd_number(usd_price)}"]
        if vnd_price is not None:
            parts.append(f"tương đương khoảng {format_vnd_number(vnd_price)}")
        chg_desc = _format_change_vi(change_24h)
        if chg_desc:
            parts.append(chg_desc)
        voice_text = normalize_for_tts(", ".join(parts) + f", cập nhật lúc {now_str}.")

        return {
            "success": True,
            "asset_type": "crypto",
            "symbol": sym,
            "name": name_vi,
            "usd_price": round(usd_price, 4),
            "vnd_price": round(vnd_price, 0) if vnd_price is not None else None,
            "change_24h_pct": round(change_24h, 2) if change_24h is not None else None,
            "high_24h_usd": round(high_24h, 4) if high_24h is not None else None,
            "low_24h_usd": round(low_24h, 4) if low_24h is not None else None,
            "updated_at": now_str,
            "sources": sources_used,
            "voice_text": voice_text,
        }

    async def get_price(self, symbol: str = "BTC") -> Dict[str, Any]:
        """Lấy giá 1 đồng Crypto (có TTL cache + Single-Flight)."""
        sym = symbol.upper().strip() or "BTC"
        key = f"crypto:{sym}"
        data, hit = await self.cache.get_or_load(
            key,
            CACHE_TTL_SECONDS["crypto"],
            lambda: self._load_crypto_snapshot(sym),
        )
        out = dict(data)
        out["cache_hit"] = hit
        return out

    async def get_major_batch(self) -> Dict[str, Any]:
        """Lấy nhanh giá bộ 3 Crypto phổ biến (Bitcoin, Ethereum, Solana)."""
        async def _load() -> Dict[str, Any]:
            pairs_json = json.dumps(["BTCUSDT", "ETHUSDT", "SOLUSDT"], separators=(",", ":"))
            url = CRYPTO_ENDPOINTS["binance_batch"].format(pairs_json=urllib.parse.quote(pairs_json))
            rows = await self.http.get_json(url, source="binance")
            items = {}
            for row in rows:
                p = row.get("symbol", "")
                sym = p.removesuffix("USDT")
                items[sym] = {
                    "usd_price": round(float(row["lastPrice"]), 2),
                    "change_24h_pct": round(float(row["priceChangePercent"]), 2),
                }
            return items

        try:
            items, hit = await self.cache.get_or_load("crypto:batch:major", CACHE_TTL_SECONDS["crypto"], _load)
            return {"success": True, "items": items, "cache_hit": hit}
        except Exception as exc:
            return {"success": False, "error": str(exc)}
