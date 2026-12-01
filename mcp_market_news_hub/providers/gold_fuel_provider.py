"""Provider tra cứu giá vàng trong nước (SJC, nhẫn tròn 9999) và giá xăng dầu VN."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from bs4 import BeautifulSoup

from config.sources import CACHE_TTL_SECONDS, VN_FUEL_ENDPOINTS, VN_GOLD_ENDPOINTS
from core.cache import TTLCache
from core.http_client import ManagedHTTPClient
from core.tts_formatter import normalize_for_tts

logger = logging.getLogger("GoldFuelProvider")
VN_TZ = timezone(timedelta(hours=7))


def _format_million_tael(million_val: float) -> str:
    return f"{million_val:.2f}".replace(".", ",") + " triệu đồng một lượng"


def _clean_fuel_label(raw_name: str) -> str:
    """Chuẩn hóa tên xăng dầu để VieNeuTTS đọc tự nhiên (tránh ALL-CAPS 'RON', 'DO')."""
    return (
        raw_name
        .replace("RON 95 mức 5", "Ron 95 mức 5")
        .replace("RON 95 mức 3", "Ron 95 mức 3")
        .replace("E5 RON 92 mức 2", "E5 Ron 92")
        .replace("Dầu DO", "Dầu diesel")
    )


def _format_fuel_voice(
    items: List[Dict[str, Any]],
    updated_at: str,
    region: Optional[str],
    fuel_hint: Optional[str] = None,
) -> str:
    use_zone2 = bool(region and ("2" in region or "vùng 2" in region.lower()))
    zone_label = "vùng 2" if use_zone2 else "vùng 1"
    field = "zone2_vnd" if use_zone2 else "zone1_vnd"

    selected = items
    if fuel_hint:
        hint = fuel_hint.lower().strip()
        filtered = []
        for it in items:
            low = it["name"].lower()
            if ("e10" in hint and "e10" in low) or ("95" in hint and "95" in low) or ("e5" in hint and "e5" in low) or ("92" in hint and "92" in low) or ("dau" in hint or "dầu" in hint or "diesel" in hint) and "dầu" in low:
                filtered.append(it)
        if filtered:
            selected = filtered

    summary_parts = []
    for it in selected[:5]:
        val_str = f"{it[field]:,}".replace(",", ".") + " đồng một lít"
        summary_parts.append(f"{_clean_fuel_label(it['name'])} là {val_str}")

    return normalize_for_tts(
        f"Giá bán lẻ xăng dầu Petrolimex {zone_label} hiện tại: "
        + ", ".join(summary_parts)
        + f", cập nhật lúc {updated_at}."
    )


class GoldFuelProvider:
    """Tra cứu giá vàng VN (PNJ JSON + CafeF/Webgia fallback) và giá xăng dầu Petrolimex."""

    def __init__(self, http_client: ManagedHTTPClient, cache: TTLCache) -> None:
        self.http = http_client
        self.cache = cache

    async def get_domestic_gold(self, brand_hint: Optional[str] = None) -> Dict[str, Any]:
        """Lấy giá vàng miếng SJC và vàng nhẫn 9999 trong nước."""
        async def _load() -> Dict[str, Any]:
            # 1. Primary: PNJ Gold JSON API (có cả SJC & nhẫn trơn PNJ 9999 + updateDate chính xác)
            try:
                payload = await self.http.get_json(VN_GOLD_ENDPOINTS["pnj_json"], source="pnj_gold")
                rows = payload.get("data") or []
                updated_at = payload.get("updateDate", datetime.now(VN_TZ).strftime("%d/%m/%Y %H:%M"))

                def _find_by_code(code: str) -> Optional[Dict[str, Any]]:
                    for r in rows:
                        if r.get("masp") == code:
                            # Giá PNJ API đơn vị 10.000đ/chỉ -> /100 = triệu đồng/lượng (vd 13570 -> 135.70 triệu/lượng)
                            return {
                                "name": r.get("tensp", code),
                                "buy_million": round(float(r["giamua"]) / 100.0, 2) if r.get("giamua") else None,
                                "sell_million": round(float(r["giaban"]) / 100.0, 2) if r.get("giaban") else None,
                            }
                    return None

                sjc = _find_by_code("SJC")
                ring = _find_by_code("N24K")
                if sjc and sjc.get("sell_million"):
                    parts = [
                        f"Giá vàng miếng SJC hiện mua vào {_format_million_tael(sjc['buy_million'])}, "
                        f"bán ra {_format_million_tael(sjc['sell_million'])}"
                    ]
                    if ring and ring.get("sell_million"):
                        parts.append(
                            f"vàng nhẫn trơn 9999 mua vào {_format_million_tael(ring['buy_million'])}, "
                            f"bán ra {_format_million_tael(ring['sell_million'])}"
                        )
                    voice = normalize_for_tts("; ".join(parts) + f", cập nhật lúc {updated_at}.")
                    return {
                        "success": True,
                        "asset_type": "gold",
                        "sjc": sjc,
                        "ring_9999": ring,
                        "updated_at": updated_at,
                        "source": "pnj_json",
                        "voice_text": voice,
                    }
            except Exception as exc:
                logger.warning(f"PNJ gold JSON lỗi: {exc}")

            # 2. Fallback: Webgia SJC HTML
            try:
                html_text = await self.http.get_text(VN_GOLD_ENDPOINTS["webgia_sjc_fallback"], source="webgia")
                soup = BeautifulSoup(html_text, "html.parser")
                updated_at = datetime.now(VN_TZ).strftime("%d/%m/%Y %H:%M")
                if soup.h1:
                    m = re.search(r"(\d{2}:\d{2}:\d{2}\s+\d{2}/\d{2}/\d{4})", soup.h1.get_text(" ", strip=True))
                    if m:
                        updated_at = m.group(1)

                for tr in soup.select("table tr"):
                    cols = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
                    row_txt = " ".join(cols).lower()
                    if "sjc 1l" in row_txt and len(cols) >= 4:
                        # Webgia ghi giá 1 chỉ (vd 13.120.000) -> *10 / 1e6 = triệu/lượng
                        buy_val = float(re.sub(r"[^\d]", "", cols[-2])) / 100_000.0
                        sell_val = float(re.sub(r"[^\d]", "", cols[-1])) / 100_000.0
                        voice = normalize_for_tts(
                            f"Giá vàng miếng SJC hiện mua vào {_format_million_tael(buy_val)}, "
                            f"bán ra {_format_million_tael(sell_val)}, cập nhật lúc {updated_at}."
                        )
                        return {
                            "success": True,
                            "asset_type": "gold",
                            "sjc": {"name": "Vàng SJC", "buy_million": round(buy_val, 2), "sell_million": round(sell_val, 2)},
                            "updated_at": updated_at,
                            "source": "webgia_sjc_fallback",
                            "voice_text": voice,
                        }
            except Exception as exc:
                logger.warning(f"Webgia gold fallback lỗi: {exc}")

            return {
                "success": False,
                "asset_type": "gold",
                "error": "GOLD_UNAVAILABLE",
                "voice_text": "Hiện chưa lấy được giá vàng trong nước từ các nguồn, bạn thử lại sau nhé.",
            }

        data, hit = await self.cache.get_or_load("vn:gold", CACHE_TTL_SECONDS["gold_vn"], _load)
        out = dict(data)
        out["cache_hit"] = hit
        if brand_hint and out.get("success") and "nhan" in brand_hint.lower() and out.get("ring_9999"):
            r = out["ring_9999"]
            out["voice_text"] = normalize_for_tts(
                f"Giá vàng nhẫn trơn 9999 hiện mua vào {_format_million_tael(r['buy_million'])}, "
                f"bán ra {_format_million_tael(r['sell_million'])}, cập nhật lúc {out['updated_at']}."
            )
        return out

    async def get_domestic_fuel(
        self,
        region: Optional[str] = None,
        fuel_hint: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Lấy giá bán lẻ xăng dầu Petrolimex hiện hành tại Việt Nam (gồm xăng E10, E5, dầu diesel)."""
        async def _load() -> Dict[str, Any]:
            try:
                html_text = await self.http.get_text(VN_FUEL_ENDPOINTS["webgia_petrolimex"], source="webgia")
                soup = BeautifulSoup(html_text, "html.parser")
                updated_at = datetime.now(VN_TZ).strftime("%d/%m/%Y")
                if soup.h1:
                    m = re.search(r"(\d{2}:\d{2}:\d{2}\s+\d{2}/\d{2}/\d{4})", soup.h1.get_text(" ", strip=True))
                    if m:
                        updated_at = m.group(1)

                items: List[Dict[str, Any]] = []
                for tr in soup.select("table tr"):
                    cols = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
                    if len(cols) == 3 and any(k in cols[0].lower() for k in ("xăng", "dầu")):
                        p1 = int(re.sub(r"[^\d]", "", cols[1]))
                        p2 = int(re.sub(r"[^\d]", "", cols[2]))
                        items.append({"name": cols[0], "zone1_vnd": p1, "zone2_vnd": p2})

                if items:
                    return {
                        "success": True,
                        "asset_type": "fuel",
                        "items": items,
                        "updated_at": updated_at,
                        "source": "webgia_petrolimex",
                    }
            except Exception as exc:
                logger.warning(f"Webgia fuel lỗi: {exc}")

            return {
                "success": False,
                "asset_type": "fuel",
                "error": "FUEL_UNAVAILABLE",
                "voice_text": "Hiện chưa lấy được bảng giá xăng dầu trong nước, bạn thử lại sau nhé.",
            }

        data, hit = await self.cache.get_or_load("vn:fuel", CACHE_TTL_SECONDS["fuel"], _load)
        out = dict(data)
        out["cache_hit"] = hit
        if out.get("success") and out.get("items"):
            out["voice_text"] = _format_fuel_voice(out["items"], out["updated_at"], region, fuel_hint=fuel_hint)
        return out
