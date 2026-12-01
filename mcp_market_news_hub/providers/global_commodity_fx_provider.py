"""Provider tra cứu Hàng hóa Thế giới (Dầu Brent, WTI, Vàng/Bạc TG) & Tỷ giá USD/VND."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from bs4 import BeautifulSoup

from config.sources import (
    CACHE_TTL_SECONDS,
    GLOBAL_ASSET_SYMBOLS,
    GLOBAL_COMMODITY_ENDPOINTS,
)
from core.cache import TTLCache
from core.http_client import ManagedHTTPClient
from core.tts_formatter import format_vi_decimal, format_vnd_number, normalize_for_tts

logger = logging.getLogger("GlobalMarketProvider")
VN_TZ = timezone(timedelta(hours=7))


def _parse_vn_float(text: str) -> Optional[float]:
    """Chuyển số định dạng VN (vd '25.650,00' hoặc '$3,651.41') sang float."""
    cleaned = re.sub(r"[^\d,.\-+]", "", text or "")
    if not cleaned:
        return None
    if "," in cleaned and "." in cleaned:
        # Nếu dấu phẩy đứng sau dấu chấm -> chuẩn VN (25.650,00); ngược lại chuẩn US (3,651.41)
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        parts = cleaned.split(",")
        if len(parts[-1]) == 2:
            cleaned = cleaned.replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    try:
        return float(cleaned)
    except ValueError:
        return None


class GlobalCommodityFXProvider:
    """Tra cứu Dầu Brent, WTI, Vàng thế giới, Bạc thế giới và Tỷ giá USD/VND."""

    def __init__(self, http_client: ManagedHTTPClient, cache: TTLCache) -> None:
        self.http = http_client
        self.cache = cache

    async def _fetch_tradingview_asset(self, asset_key: str) -> Optional[Dict[str, Any]]:
        """Lấy giá hợp đồng tương lai front-month real-time từ TradingView Scanner cho dầu Brent / WTI."""
        tv_ticker = GLOBAL_ASSET_SYMBOLS.get(asset_key, {}).get("tradingview")
        if not tv_ticker:
            return None

        payload = await self.http.post_json(
            GLOBAL_COMMODITY_ENDPOINTS["tradingview_global_scan"],
            source="tradingview",
            json_body={
                "symbols": {"tickers": [tv_ticker]},
                "columns": ["name", "close", "change", "change_abs"],
            },
        )
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not rows or not isinstance(rows, list):
            return None
        cols = rows[0].get("d") if isinstance(rows[0], dict) else None
        if not cols or len(cols) < 4 or cols[1] is None:
            return None

        price = float(cols[1])
        change_pct = float(cols[2]) if cols[2] is not None else None
        change_abs = float(cols[3]) if cols[3] is not None else None
        return {
            "price": price,
            "change": round(change_abs, 2) if change_abs is not None else None,
            "change_pct": round(change_pct, 2) if change_pct is not None else None,
            "updated_at": datetime.now(VN_TZ).strftime("%H:%M ngày %d/%m/%Y"),
            "source": "tradingview",
        }

    async def _fetch_yahoo_asset(self, asset_key: str) -> Dict[str, Any]:
        info = GLOBAL_ASSET_SYMBOLS[asset_key]
        url = GLOBAL_COMMODITY_ENDPOINTS["yahoo_chart"].format(symbol=info["yahoo"])
        payload = await self.http.get_json(url, source="yahoo_finance")
        meta = payload["chart"]["result"][0]["meta"]

        price = float(meta["regularMarketPrice"])
        prev_close = meta.get("chartPreviousClose")
        change = price - float(prev_close) if prev_close is not None else None
        pct = meta.get("regularMarketChangePercent")
        if pct is None and prev_close:
            pct = (change / float(prev_close)) * 100 if change is not None else None

        mkt_ts = meta.get("regularMarketTime")
        updated_at = (
            datetime.fromtimestamp(int(mkt_ts), tz=VN_TZ).strftime("%H:%M ngày %d/%m/%Y")
            if mkt_ts
            else datetime.now(VN_TZ).strftime("%H:%M ngày %d/%m/%Y")
        )
        return {
            "price": price,
            "change": round(change, 2) if change is not None else None,
            "change_pct": round(float(pct), 2) if pct is not None else None,
            "updated_at": updated_at,
            "source": "yahoo_finance",
        }

    async def _fetch_webgia_world_fallback(self, asset_key: str) -> Optional[Dict[str, Any]]:
        """Fallback đọc bảng Vàng TG / Dầu Brent / WTI từ Webgia khi Yahoo Finance lỗi."""
        if asset_key not in ("OIL_BRENT", "OIL_WTI", "WORLD_GOLD"):
            return None
        html_text = await self.http.get_text(
            GLOBAL_COMMODITY_ENDPOINTS["webgia_world_fallback"],
            source="webgia",
        )
        soup = BeautifulSoup(html_text, "html.parser")
        target_label = {"OIL_BRENT": "brent", "OIL_WTI": "wti", "WORLD_GOLD": "giá vàng thế giới"}[asset_key]

        if asset_key == "WORLD_GOLD":
            for tr in soup.select("table tr"):
                txt = tr.get_text(" ", strip=True)
                if "$" in txt and ("%" in txt):
                    cols = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
                    if cols and cols[0].startswith("$"):
                        price = _parse_vn_float(cols[0])
                        pct = _parse_vn_float(cols[-1]) if len(cols) >= 3 else None
                        if price is not None:
                            return {
                                "price": price,
                                "change": _parse_vn_float(cols[1]) if len(cols) >= 2 else None,
                                "change_pct": pct,
                                "updated_at": datetime.now(VN_TZ).strftime("%H:%M ngày %d/%m/%Y"),
                                "source": "webgia_fallback",
                            }
        else:
            for tr in soup.select("table tr"):
                cols = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
                if cols and target_label in cols[0].lower() and len(cols) >= 2:
                    price = _parse_vn_float(cols[1])
                    if price is not None:
                        return {
                            "price": price,
                            "change": _parse_vn_float(cols[2]) if len(cols) >= 3 else None,
                            "change_pct": _parse_vn_float(cols[3]) if len(cols) >= 4 else None,
                            "updated_at": datetime.now(VN_TZ).strftime("%H:%M ngày %d/%m/%Y"),
                            "source": "webgia_fallback",
                        }
        return None

    async def _fetch_vcb_fx_details(self) -> Optional[Dict[str, Any]]:
        """Lấy tỷ giá USD/VND mua tiền mặt, mua chuyển khoản và bán ra tại Vietcombank (qua Webgia)."""
        try:
            html_text = await self.http.get_text(GLOBAL_COMMODITY_ENDPOINTS["webgia_fx_vcb"], source="webgia")
            soup = BeautifulSoup(html_text, "html.parser")
            updated_at = ""
            if soup.h1:
                m = re.search(r"(\d{2}:\d{2}:\d{2}\s+\d{2}/\d{2}/\d{4})", soup.h1.get_text(" ", strip=True))
                if m:
                    updated_at = m.group(1)
            for tr in soup.select("table tr"):
                cols = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
                if cols and cols[0].upper() == "USD" and len(cols) >= 5:
                    return {
                        "buy_cash": _parse_vn_float(cols[2]),
                        "buy_transfer": _parse_vn_float(cols[3]),
                        "sell": _parse_vn_float(cols[4]),
                        "updated_at": updated_at or datetime.now(VN_TZ).strftime("%H:%M ngày %d/%m/%Y"),
                        "source": "vietcombank_webgia",
                    }
        except Exception as exc:
            logger.warning(f"Không lấy được tỷ giá VCB fallback: {exc}")
        return None

    async def get_asset(self, asset_key: str) -> Dict[str, Any]:
        """Tra cứu dầu Brent, dầu WTI, vàng thế giới, bạc thế giới hoặc tỷ giá USD/VND."""
        if asset_key not in GLOBAL_ASSET_SYMBOLS:
            return {
                "success": False,
                "error": "UNSUPPORTED_GLOBAL_ASSET",
                "voice_text": f"Chưa hỗ trợ tra cứu mã hàng hóa quốc tế '{asset_key}'.",
            }

        ttl = CACHE_TTL_SECONDS["forex"] if asset_key == "USD_VND" else CACHE_TTL_SECONDS["commodity_global"]

        async def _load() -> Dict[str, Any]:
            info = GLOBAL_ASSET_SYMBOLS[asset_key]
            name_vi = info["name_vi"]

            if asset_key == "USD_VND":
                vcb = await self._fetch_vcb_fx_details()
                yahoo_rate = None
                try:
                    yahoo_rate = await self._fetch_yahoo_asset("USD_VND")
                except Exception as exc:
                    logger.warning(f"Yahoo USDVND lỗi: {exc}")

                if vcb and vcb.get("sell"):
                    voice = normalize_for_tts(
                        f"Tỷ giá đô la Mỹ tại Vietcombank hiện mua chuyển khoản là "
                        f"{format_vnd_number(vcb['buy_transfer'] or vcb['buy_cash'])}, "
                        f"bán ra là {format_vnd_number(vcb['sell'])}, "
                        f"cập nhật lúc {vcb['updated_at']}."
                    )
                    return {
                        "success": True,
                        "asset_type": "forex",
                        "symbol": "USD_VND",
                        "name": name_vi,
                        "buy_cash": vcb.get("buy_cash"),
                        "buy_transfer": vcb.get("buy_transfer"),
                        "sell": vcb.get("sell"),
                        "interbank_rate": round(yahoo_rate["price"], 2) if yahoo_rate else None,
                        "updated_at": vcb["updated_at"],
                        "source": vcb["source"],
                        "voice_text": voice,
                    }

                if yahoo_rate:
                    voice = normalize_for_tts(
                        f"Tỷ giá đô la Mỹ trên thị trường liên ngân hàng hiện quanh mức "
                        f"{format_vnd_number(yahoo_rate['price'])}, cập nhật lúc {yahoo_rate['updated_at']}."
                    )
                    return {
                        "success": True,
                        "asset_type": "forex",
                        "symbol": "USD_VND",
                        "name": name_vi,
                        "interbank_rate": round(yahoo_rate["price"], 2),
                        "updated_at": yahoo_rate["updated_at"],
                        "source": yahoo_rate["source"],
                        "voice_text": voice,
                    }

                return {
                    "success": False,
                    "symbol": "USD_VND",
                    "error": "FX_UNAVAILABLE",
                    "voice_text": "Hiện chưa lấy được tỷ giá đô la Mỹ từ các nguồn, bạn thử lại sau nhé.",
                }

            # Hàng hóa thế giới: ưu tiên TradingView front-month nếu cấu hình (Brent/WTI), fallback Yahoo + Webgia
            quote: Optional[Dict[str, Any]] = None
            fetchers = []
            if info.get("tradingview"):
                fetchers.append(("TradingView", self._fetch_tradingview_asset))
            fetchers.extend([
                ("Yahoo Finance", self._fetch_yahoo_asset),
                ("Webgia fallback", self._fetch_webgia_world_fallback),
            ])
            for source_label, fetcher in fetchers:
                try:
                    candidate = await fetcher(asset_key)
                    if candidate and candidate.get("price"):
                        quote = candidate
                        break
                except Exception as exc:
                    logger.warning(f"{source_label} lỗi cho {asset_key}: {exc}")

            if not quote:
                return {
                    "success": False,
                    "symbol": asset_key,
                    "error": "COMMODITY_UNAVAILABLE",
                    "voice_text": normalize_for_tts(
                        f"Hiện chưa lấy được giá {name_vi} do nguồn dữ liệu đang gián đoạn."
                    ),
                }

            price = quote["price"]
            pct = quote.get("change_pct")
            unit_vi = "đô la Mỹ một thùng" if "thùng" in info["unit"] else "đô la Mỹ một ao"
            price_str = format_vi_decimal(price, 2)
            pct_str = ""
            if pct is not None:
                if pct > 0:
                    pct_str = f", tăng {format_vi_decimal(pct, 2)}%"
                elif pct < 0:
                    pct_str = f", giảm {format_vi_decimal(abs(pct), 2)}%"

            voice = normalize_for_tts(
                f"Giá {name_vi} hiện ở mức {price_str} {unit_vi}{pct_str}, cập nhật lúc {quote['updated_at']}."
            )
            return {
                "success": True,
                "asset_type": "commodity_global",
                "symbol": asset_key,
                "name": name_vi,
                "price": round(price, 2),
                "unit": info["unit"],
                "change": quote.get("change"),
                "change_pct": quote.get("change_pct"),
                "updated_at": quote["updated_at"],
                "source": quote["source"],
                "voice_text": voice,
            }

        data, hit = await self.cache.get_or_load(f"global:{asset_key}", ttl, _load)
        out = dict(data)
        out["cache_hit"] = hit
        return out
