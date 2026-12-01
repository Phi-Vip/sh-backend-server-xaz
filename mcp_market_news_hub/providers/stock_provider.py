"""Provider tra cứu VN-Index, HNX-Index, UPCoM và giá cổ phiếu bất kỳ trên sàn VN."""

from __future__ import annotations

import logging
import re
import unicodedata
from typing import Any, Dict, Optional

from config.sources import VN_STOCK_ENDPOINTS, VOICE_ALIAS_MAP
from core.cache import TTLCache, get_vn_stock_ttl
from core.http_client import ManagedHTTPClient
from core.tts_formatter import normalize_for_tts

logger = logging.getLogger("StockProvider")


def _strip_accents(text: str) -> str:
    s = unicodedata.normalize("NFD", text or "")
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    return s.replace("đ", "d").replace("Đ", "D")


def resolve_market_symbol(raw_query: Optional[str]) -> str:
    """Chuẩn hóa câu hỏi STT / tên doanh nghiệp / mã chứng khoán thành mã chuẩn."""
    if not raw_query:
        return ""
    norm = re.sub(r"[^a-z0-9\s]", " ", _strip_accents(raw_query).lower())
    norm = re.sub(r"\s+", " ", norm).strip()
    if norm in VOICE_ALIAS_MAP:
        return VOICE_ALIAS_MAP[norm]
    for alias, code in VOICE_ALIAS_MAP.items():
        if len(alias) >= 4 and alias in norm:
            return code
    token = re.sub(r"[^A-Z0-9]", "", _strip_accents(raw_query).upper())
    return token


def _index_voice_name(code: str) -> str:
    mapping = {
        "VNINDEX": "chỉ số Vn Index",
        "HNX": "chỉ số Hnx Index",
        "UPCOM": "chỉ số Upcom",
    }
    return mapping.get(code, code)


class StockMarketProvider:
    """Tra cứu chỉ số thị trường VN và giá cổ phiếu bất kỳ (HOSE, HNX, UPCoM)."""

    def __init__(self, http_client: ManagedHTTPClient, cache: TTLCache) -> None:
        self.http = http_client
        self.cache = cache

    async def get_index(self, index_name: str = "VNINDEX") -> Dict[str, Any]:
        """Tra cứu VN-Index, HNX hoặc UPCOM."""
        resolved = resolve_market_symbol(index_name) or "VNINDEX"
        if resolved not in ("VNINDEX", "HNX", "UPCOM"):
            resolved = "VNINDEX"

        ttl = get_vn_stock_ttl()

        async def _load() -> Dict[str, Any]:
            url = VN_STOCK_ENDPOINTS["vndirect_index"].format(symbol=resolved)
            try:
                payload = await self.http.get_json(url, source="vndirect")
                rows = payload.get("data") or []
                if rows:
                    row = rows[0]
                    close_val = float(row["close"])
                    chg = float(row.get("change", 0.0))
                    pct = float(row.get("pctChange", 0.0))
                    date_str = row.get("date", "")
                    time_str = row.get("time", "")
                    advances = int(row.get("advances", 0) or 0)
                    declines = int(row.get("declines", 0) or 0)
                    val_bil = float(row.get("accumulatedVal", 0.0) or 0.0) / 1e12

                    trend = f"tăng {chg:.2f} điểm ({pct:+.2f}%)" if chg > 0 else (
                        f"giảm {abs(chg):.2f} điểm ({pct:.2f}%)" if chg < 0 else "đi ngang 0 điểm"
                    )
                    label = _index_voice_name(resolved)
                    voice = normalize_for_tts(
                        f"{label} đang ở mức {close_val:,.2f} điểm, {trend}, "
                        f"có {advances} mã tăng và {declines} mã giảm, "
                        f"thanh khoản đạt khoảng {val_bil:,.1f} nghìn tỷ đồng, cập nhật {time_str} ngày {date_str}."
                    )
                    return {
                        "success": True,
                        "asset_type": "index",
                        "symbol": resolved,
                        "close": round(close_val, 2),
                        "change": round(chg, 2),
                        "pct_change": round(pct, 2),
                        "advances": advances,
                        "declines": declines,
                        "value_trillion_vnd": round(val_bil, 2),
                        "updated_at": f"{time_str} {date_str}".strip(),
                        "source": "vndirect",
                        "voice_text": voice,
                    }
            except Exception as exc:
                logger.warning(f"VNDirect index lỗi cho {resolved}: {exc}")

            return {
                "success": False,
                "symbol": resolved,
                "error": "INDEX_NOT_FOUND",
                "voice_text": normalize_for_tts(f"Hiện chưa lấy được dữ liệu của {_index_voice_name(resolved)}."),
            }

        data, hit = await self.cache.get_or_load(f"stock:index:{resolved}", ttl, _load)
        out = dict(data)
        out["cache_hit"] = hit
        return out

    async def get_stock(self, symbol_or_name: str) -> Dict[str, Any]:
        """Tra cứu giá hiện tại của mã chứng khoán bất kỳ trên HOSE/HNX/UPCoM."""
        code = resolve_market_symbol(symbol_or_name)
        if not code or len(code) < 2 or len(code) > 10:
            return {
                "success": False,
                "error": "INVALID_STOCK_SYMBOL",
                "voice_text": "Bạn nói rõ lại mã cổ phiếu hoặc tên công ty muốn tra cứu giúp mình nhé.",
            }

        ttl = get_vn_stock_ttl()

        async def _load() -> Dict[str, Any]:
            # 1. Primary: VNDirect finfo-api
            try:
                url = VN_STOCK_ENDPOINTS["vndirect_stock"].format(symbol=code)
                payload = await self.http.get_json(url, source="vndirect")
                rows = payload.get("data") or []
                if rows:
                    row = rows[0]
                    price_k = float(row["close"])
                    price_vnd = round(price_k * 1000)
                    chg_k = float(row.get("change", 0.0))
                    pct = float(row.get("pctChange", 0.0))
                    floor = row.get("floor", "")
                    vol = int(float(row.get("nmVolume", 0) or 0))
                    ref_vnd = round(float(row.get("basicPrice", 0) or 0) * 1000)
                    ceil_vnd = round(float(row.get("ceilingPrice", 0) or 0) * 1000)
                    floor_vnd = round(float(row.get("floorPrice", 0) or 0) * 1000)
                    date_str = row.get("date", "")
                    time_str = row.get("time", "")

                    chg_desc = (
                        f"tăng {abs(pct):.2f}%"
                        if chg_k > 0
                        else (f"giảm {abs(pct):.2f}%" if chg_k < 0 else "đứng giá tham chiếu")
                    )
                    price_spoken = f"{price_vnd:,}".replace(",", ".")
                    voice = normalize_for_tts(
                        f"Cổ phiếu {code} trên sàn {floor} hiện có giá {price_spoken} đồng một cổ phiếu, "
                        f"{chg_desc}, khối lượng khớp lệnh {vol:,} cổ phiếu, cập nhật {time_str} ngày {date_str}."
                    )
                    return {
                        "success": True,
                        "asset_type": "stock",
                        "symbol": code,
                        "floor": floor,
                        "price_vnd": price_vnd,
                        "reference_vnd": ref_vnd,
                        "ceiling_vnd": ceil_vnd,
                        "floor_vnd": floor_vnd,
                        "change_pct": round(pct, 2),
                        "volume": vol,
                        "updated_at": f"{time_str} {date_str}".strip(),
                        "source": "vndirect",
                        "voice_text": voice,
                    }
            except Exception as exc:
                logger.warning(f"VNDirect stock lỗi cho {code}: {exc}")

            # 2. Fallback: CafeF PriceHistory
            try:
                url_cf = VN_STOCK_ENDPOINTS["cafef_history"].format(symbol=code)
                cf_json = await self.http.get_json(url_cf, source="cafef")
                cf_rows = (cf_json.get("Data") or {}).get("Data") or []
                if cf_rows:
                    row = cf_rows[0]
                    price_vnd = round(float(row["GiaDongCua"]) * 1000)
                    ngay = row.get("Ngay", "")
                    thay_doi = row.get("ThayDoi", "")
                    price_spoken = f"{price_vnd:,}".replace(",", ".")
                    voice = normalize_for_tts(
                        f"Cổ phiếu {code} hiện có giá {price_spoken} đồng một cổ phiếu ({thay_doi}), ngày {ngay}."
                    )
                    return {
                        "success": True,
                        "asset_type": "stock",
                        "symbol": code,
                        "price_vnd": price_vnd,
                        "change_text": thay_doi,
                        "updated_at": ngay,
                        "source": "cafef_fallback",
                        "voice_text": voice,
                    }
            except Exception as exc:
                logger.warning(f"CafeF stock fallback lỗi cho {code}: {exc}")

            return {
                "success": False,
                "symbol": code,
                "error": "STOCK_NOT_FOUND",
                "voice_text": f"Không tìm thấy dữ liệu cho mã cổ phiếu {code}, bạn kiểm tra lại giúp mình nhé.",
            }

        data, hit = await self.cache.get_or_load(f"stock:eq:{code}", ttl, _load)
        out = dict(data)
        out["cache_hit"] = hit
        return out
