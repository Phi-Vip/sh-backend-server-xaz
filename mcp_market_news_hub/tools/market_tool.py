"""MCP Tool vn_market_lookup: Tra cứu thị trường VN, Hàng hóa TG, Crypto & Tỷ giá."""

from __future__ import annotations

import asyncio
from typing import Any, Dict, Optional

from config.sources import CRYPTO_SYMBOL_MAP, GLOBAL_ASSET_SYMBOLS
from core.cache import TTLCache
from core.http_client import ManagedHTTPClient
from core.tts_formatter import format_vi_decimal, normalize_for_tts
from providers.crypto_provider import CryptoProvider
from providers.global_commodity_fx_provider import GlobalCommodityFXProvider
from providers.gold_fuel_provider import GoldFuelProvider
from providers.stock_provider import StockMarketProvider, resolve_market_symbol
from tools import ToolRegistry

_GLOBAL_ASSET_TYPE_MAP: Dict[str, str] = {
    "world_gold": "WORLD_GOLD",
    "silver": "WORLD_SILVER",
    "oil_brent": "OIL_BRENT",
    "oil_wti": "OIL_WTI",
    "forex": "USD_VND",
}

TAEL_GRAMS = 37.5
TROY_OUNCE_GRAMS = 31.1034768
TAEL_PER_TROY_OUNCE = TAEL_GRAMS / TROY_OUNCE_GRAMS  # ~1.20565303 lượng / troy ounce


def compute_world_gold_vn_comparison(
    world_price_usd: float,
    usd_vnd_rate: Optional[float],
    sjc_sell_million: Optional[float] = None,
) -> Dict[str, Any]:
    """Quy đổi chính xác giá vàng thế giới (USD/troy ounce) sang triệu đồng/lượng và tính chênh lệch với SJC."""
    if not world_price_usd or world_price_usd <= 0 or not usd_vnd_rate or usd_vnd_rate <= 0:
        return {}

    converted_vnd_per_tael = float(world_price_usd) * TAEL_PER_TROY_OUNCE * float(usd_vnd_rate)
    converted_million = converted_vnd_per_tael / 1_000_000.0
    result: Dict[str, Any] = {
        "converted_vnd_per_tael": int(round(converted_vnd_per_tael)),
        "converted_million": round(converted_million, 2),
        "fx_rate_used": round(float(usd_vnd_rate), 2),
    }

    if sjc_sell_million is not None and sjc_sell_million > 0:
        spread_million = float(sjc_sell_million) - converted_million
        spread_pct = ((float(sjc_sell_million) / converted_million) - 1.0) * 100.0 if converted_million > 0 else 0.0
        result["sjc_sell_million"] = round(float(sjc_sell_million), 2)
        result["sjc_spread_million"] = round(spread_million, 2)
        result["sjc_spread_pct"] = round(spread_pct, 1)

    return result

MARKET_LOOKUP_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "asset_type": {
            "type": "string",
            "enum": [
                "gold",
                "world_gold",
                "silver",
                "fuel",
                "oil_brent",
                "oil_wti",
                "index",
                "stock",
                "crypto",
                "forex",
                "overview",
            ],
            "description": (
                "Loại tài sản cần tra cứu: gold (vàng SJC/nhẫn VN), world_gold (vàng thế giới), "
                "silver (bạc thế giới), fuel (xăng dầu VN: E10 RON 95, E5 RON 92, dầu diesel), "
                "oil_brent (dầu thô thế giới — trả về CẢ dầu Brent lẫn dầu WTI cùng lúc; LƯU Ý STT tiếng Việt hay nghe nhầm 'giá dầu (thế giới)' "
                "thành 'giá giàu (thế giới)' hoặc 'giá rầu', khi gặp cụm này phải chọn oil_brent chứ KHÔNG chọn world_gold), "
                "oil_wti (dầu WTI, cũng trả kèm dầu Brent), "
                "index (VN-Index/HNX/UPCoM), stock (mã cổ phiếu VN bất kỳ), "
                "crypto (Bitcoin/Ethereum/Solana...), forex (tỷ giá USD/VND), overview (tổng quan thị trường)."
            ),
        },
        "symbol": {
            "type": "string",
            "description": "Mã chứng khoán (vd FPT, VCB, HPG), tên công ty, mã coin (BTC, ETH, SOL), loại xăng (E10, E5, diesel) hoặc chỉ số.",
        },
        "region_or_brand": {
            "type": "string",
            "description": "Tùy chọn thương hiệu vàng (vd nhan tron, sjc) hoặc vùng giá xăng (vung 1, vung 2).",
        },
    },
    "required": ["asset_type"],
}


class MarketLookupService:
    """Điều phối thống nhất mọi truy vấn thị trường cho tool vn_market_lookup."""

    def __init__(self, http_client: ManagedHTTPClient, cache: TTLCache) -> None:
        self.crypto = CryptoProvider(http_client, cache)
        self.global_mkt = GlobalCommodityFXProvider(http_client, cache)
        self.stock = StockMarketProvider(http_client, cache)
        self.gold_fuel = GoldFuelProvider(http_client, cache)

    async def _build_overview(self) -> Dict[str, Any]:
        """Tổng hợp nhanh các chỉ số cốt lõi song song: VN-Index, Vàng SJC, Xăng VN, Dầu Brent, Bitcoin, USD/VND."""
        idx_res, gold_res, fuel_res, brent_res, btc_res, fx_res = await asyncio.gather(
            self.stock.get_index("VNINDEX"),
            self.gold_fuel.get_domestic_gold(),
            self.gold_fuel.get_domestic_fuel(),
            self.global_mkt.get_asset("OIL_BRENT"),
            self.crypto.get_price("BTC"),
            self.global_mkt.get_asset("USD_VND"),
        )
        segments = []
        if idx_res.get("success"):
            sign = "+" if idx_res["pct_change"] >= 0 else "-"
            segments.append(
                f"chỉ số Vn Index đạt {format_vi_decimal(idx_res['close'], 2)} điểm "
                f"({sign}{format_vi_decimal(abs(idx_res['pct_change']), 2)}%)"
            )
        if gold_res.get("success") and gold_res.get("sjc"):
            sjc = gold_res["sjc"]
            segments.append(f"vàng miếng SJC bán ra {sjc['sell_million']:.2f}".replace(".", ",") + " triệu đồng một lượng")
        if fuel_res.get("success") and fuel_res.get("items"):
            e10_lvl3 = next((it for it in fuel_res["items"] if "e10" in it["name"].lower() and "mức 3" in it["name"].lower()), None)
            top_fuel = e10_lvl3 or fuel_res["items"][0]
            p = f"{top_fuel['zone1_vnd']:,}".replace(",", ".")
            fuel_label = top_fuel["name"].replace("RON", "Ron").replace("Xăng ", "xăng ")
            segments.append(f"{fuel_label} giá {p} đồng một lít")
        if brent_res.get("success"):
            segments.append(f"dầu Brent ở mức {format_vi_decimal(brent_res['price'], 2)} đô la Mỹ một thùng")
        if btc_res.get("success"):
            segments.append(f"Bitcoin giá {btc_res['usd_price']:,.0f}".replace(",", ".") + " đô la Mỹ")
        if fx_res.get("success") and fx_res.get("sell"):
            sell_str = f"{int(round(fx_res['sell'])):,}".replace(",", ".")
            segments.append(f"tỷ giá đô la Mỹ bán ra {sell_str} đồng")

        if not segments:
            return {
                "success": False,
                "asset_type": "overview",
                "error": "OVERVIEW_UNAVAILABLE",
                "voice_text": "Hiện chưa tổng hợp được dữ liệu thị trường từ các nguồn, bạn thử lại sau nhé.",
            }

        voice = normalize_for_tts("Tổng quan thị trường hôm nay: " + ", ".join(segments) + ".")
        return {
            "success": True,
            "asset_type": "overview",
            "components": {
                "vnindex": idx_res,
                "gold_vn": gold_res,
                "fuel_vn": fuel_res,
                "oil_brent": brent_res,
                "bitcoin": btc_res,
                "usd_vnd": fx_res,
            },
            "voice_text": voice,
        }

    async def _get_world_gold_with_comparison(self) -> Dict[str, Any]:
        """Lấy giá vàng thế giới kèm quy đổi chuẩn sang triệu đồng/lượng và mức chênh với vàng SJC."""
        world_res, fx_res, gold_res = await asyncio.gather(
            self.global_mkt.get_asset("WORLD_GOLD"),
            self.global_mkt.get_asset("USD_VND"),
            self.gold_fuel.get_domestic_gold(brand_hint="sjc"),
            return_exceptions=True,
        )
        if isinstance(world_res, Exception) or not isinstance(world_res, dict) or not world_res.get("success"):
            if isinstance(world_res, dict):
                return world_res
            return {
                "success": False,
                "symbol": "WORLD_GOLD",
                "error": "COMMODITY_UNAVAILABLE",
                "voice_text": "Hiện chưa lấy được giá Vàng thế giới do nguồn dữ liệu đang gián đoạn.",
            }

        fx_rate = None
        if isinstance(fx_res, dict) and fx_res.get("success"):
            fx_rate = fx_res.get("sell") or fx_res.get("buy_transfer") or fx_res.get("buy_cash")

        sjc_sell = None
        if isinstance(gold_res, dict) and gold_res.get("success") and isinstance(gold_res.get("sjc"), dict):
            sjc_sell = gold_res["sjc"].get("sell_million")

        comp = compute_world_gold_vn_comparison(world_res.get("price", 0), fx_rate, sjc_sell)
        if not comp:
            return world_res

        out = dict(world_res)
        out["vn_comparison"] = comp
        fx_str = f"{int(round(comp['fx_rate_used'])):,}".replace(",", ".")
        converted_str = format_vi_decimal(comp["converted_million"], 2)
        extra_sentence = (
            f" Quy đổi theo tỷ giá {fx_str} đồng một đô la Mỹ (chưa tính thuế phí), "
            f"1 lượng vàng thế giới tương đương khoảng {converted_str} triệu đồng"
        )
        if "sjc_spread_million" in comp:
            spread_val = comp["sjc_spread_million"]
            spread_str = format_vi_decimal(abs(spread_val), 2)
            relation = "thấp hơn" if spread_val >= 0 else "cao hơn"
            extra_sentence += f", {relation} vàng miếng SJC bán ra khoảng {spread_str} triệu đồng một lượng"
        extra_sentence += "."

        base_voice = str(out.get("voice_text", "")).strip()
        if base_voice and not base_voice.endswith("."):
            base_voice += "."
        out["voice_text"] = normalize_for_tts(base_voice + extra_sentence)
        return out

    @staticmethod
    def _format_oil_clause(res: Dict[str, Any]) -> str:
        """Tạo vế câu ngắn đọc giá và % thay đổi của 1 loại dầu thô."""
        name = res.get("name") or res.get("symbol", "Dầu thô")
        price_str = format_vi_decimal(float(res["price"]), 2)
        pct = res.get("change_pct")
        pct_str = ""
        if pct is not None:
            if pct > 0:
                pct_str = f", tăng {format_vi_decimal(float(pct), 2)}%"
            elif pct < 0:
                pct_str = f", giảm {format_vi_decimal(abs(float(pct)), 2)}%"
        return f"{name} ở mức {price_str} đô la Mỹ một thùng{pct_str}"

    async def _get_global_oil_pair(self, primary_key: str = "OIL_BRENT") -> Dict[str, Any]:
        """Lấy song song cả dầu thô Brent và WTI để trả lời trọn vẹn 1 lần khi người dùng hỏi giá dầu thế giới."""
        brent_res, wti_res = await asyncio.gather(
            self.global_mkt.get_asset("OIL_BRENT"),
            self.global_mkt.get_asset("OIL_WTI"),
            return_exceptions=True,
        )
        brent_ok = isinstance(brent_res, dict) and brent_res.get("success")
        wti_ok = isinstance(wti_res, dict) and wti_res.get("success")

        primary_res = brent_res if primary_key == "OIL_BRENT" else wti_res
        secondary_res = wti_res if primary_key == "OIL_BRENT" else brent_res
        primary_ok = brent_ok if primary_key == "OIL_BRENT" else wti_ok
        secondary_ok = wti_ok if primary_key == "OIL_BRENT" else brent_ok

        if not primary_ok:
            if secondary_ok and isinstance(secondary_res, dict):
                return dict(secondary_res)
            if isinstance(primary_res, dict):
                return primary_res
            return {
                "success": False,
                "symbol": primary_key,
                "error": "COMMODITY_UNAVAILABLE",
                "voice_text": "Hiện chưa lấy được giá dầu thô thế giới do nguồn dữ liệu đang gián đoạn.",
            }

        out = dict(primary_res)
        if secondary_ok and isinstance(secondary_res, dict):
            out["pair"] = {
                "brent": brent_res if brent_ok else None,
                "wti": wti_res if wti_ok else None,
            }
            updated_at = primary_res.get("updated_at") or secondary_res.get("updated_at", "")
            combined_voice = (
                f"Giá {self._format_oil_clause(primary_res)}; "
                f"{self._format_oil_clause(secondary_res)}, "
                f"cập nhật lúc {updated_at}."
            )
            out["voice_text"] = normalize_for_tts(combined_voice)
        return out

    async def execute(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Thực thi tra cứu theo asset_type và tự chuẩn hóa STT symbol."""
        asset_type = str(arguments.get("asset_type", "")).strip().lower()
        symbol = arguments.get("symbol")
        region_or_brand = arguments.get("region_or_brand")

        resolved_sym = resolve_market_symbol(symbol) if symbol else ""

        # Tự điều hướng thông minh nếu symbol thuộc nhóm quốc tế / crypto / chỉ số
        if resolved_sym in GLOBAL_ASSET_SYMBOLS and asset_type in ("stock", "gold", "fuel", "world_gold", ""):
            if resolved_sym == "WORLD_GOLD":
                return await self._get_world_gold_with_comparison()
            if resolved_sym in ("OIL_BRENT", "OIL_WTI"):
                return await self._get_global_oil_pair(primary_key=resolved_sym)
            return await self.global_mkt.get_asset(resolved_sym)
        if resolved_sym in CRYPTO_SYMBOL_MAP and asset_type in ("stock", ""):
            return await self.crypto.get_price(resolved_sym)
        if resolved_sym in ("VNINDEX", "HNX", "UPCOM") and asset_type == "stock":
            return await self.stock.get_index(resolved_sym)

        if asset_type == "world_gold":
            return await self._get_world_gold_with_comparison()
        if asset_type in ("oil_brent", "oil_wti"):
            return await self._get_global_oil_pair(primary_key=_GLOBAL_ASSET_TYPE_MAP[asset_type])
        if asset_type in _GLOBAL_ASSET_TYPE_MAP:
            return await self.global_mkt.get_asset(_GLOBAL_ASSET_TYPE_MAP[asset_type])
        if asset_type == "gold":
            return await self.gold_fuel.get_domestic_gold(brand_hint=region_or_brand or symbol)
        if asset_type == "fuel":
            return await self.gold_fuel.get_domestic_fuel(region=region_or_brand, fuel_hint=symbol)
        if asset_type == "crypto":
            return await self.crypto.get_price(resolved_sym or "BTC")
        if asset_type == "index":
            return await self.stock.get_index(resolved_sym or "VNINDEX")
        if asset_type == "stock":
            return await self.stock.get_stock(symbol or "")
        if asset_type == "overview":
            return await self._build_overview()

        return {
            "success": False,
            "error": "INVALID_ASSET_TYPE",
            "voice_text": f"Chưa hỗ trợ loại tài sản '{asset_type}'.",
        }


def register_market_tool(registry: ToolRegistry, http_client: ManagedHTTPClient, cache: TTLCache) -> MarketLookupService:
    """Đăng ký tool vn_market_lookup vào ToolRegistry."""
    service = MarketLookupService(http_client=http_client, cache=cache)
    registry.register(
        name="vn_market_lookup",
        description=(
            "Tra cứu giá vàng trong nước/thế giới, bạc thế giới, xăng dầu, dầu Brent & WTI (khi hỏi giá dầu "
            "hãy đọc đầy đủ cả hai loại Brent và WTI trong 1 lần trả lời), "
            "chỉ số VN-Index/HNX/UPCoM, giá cổ phiếu Việt Nam bất kỳ, Crypto (Bitcoin, Ethereum, Solana...) "
            "và tỷ giá USD/VND theo thời gian thực."
        ),
        input_schema=MARKET_LOOKUP_SCHEMA,
        handler=service.execute,
    )
    return service
