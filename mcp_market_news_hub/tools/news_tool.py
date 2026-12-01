"""MCP Tools vn_news_briefing và vn_daily_digest cho Port 8006."""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional

from core.cache import TTLCache
from core.http_client import ManagedHTTPClient
from core.tts_formatter import normalize_for_tts
from providers.news_provider import NewsRSSProvider
from providers.search_provider import WebSearchFallbackProvider
from tools import ToolRegistry
from tools.market_tool import MarketLookupService

NEWS_BRIEFING_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "source": {
            "type": "string",
            "enum": ["vtv", "cafef", "all"],
            "description": "Nguồn báo chí: vtv (VTV.vn thời sự/đời sống/chính trị/thế giới), cafef (CafeF.vn vĩ mô/chứng khoán/tài chính), all (cả hai).",
        },
        "category": {
            "type": "string",
            "description": "Chuyên mục: thoi_su, chinh_tri, xa_hoi, doi_song, the_gioi, kinh_te, vi_mo, chung_khoan, doanh_nghiep, bat_dong_san, home.",
        },
        "query": {
            "type": "string",
            "description": "Từ khóa tìm kiếm cụ thể nếu người dùng hỏi về một sự kiện/chủ đề riêng.",
        },
        "limit": {
            "type": "integer",
            "description": "Số lượng tin trả về (mặc định 5, tối đa 8).",
        },
        "include_detail": {
            "type": "boolean",
            "description": "True nếu người dùng muốn nghe tóm tắt chi tiết nội dung bài báo thay vì chỉ điểm tiêu đề.",
        },
    },
}

DAILY_DIGEST_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "focus": {
            "type": "string",
            "enum": ["all", "news", "finance", "global"],
            "description": "Trọng tâm bản tin tổng hợp: all (đủ tin nóng + thị trường), news (thời sự + vĩ mô), finance (thị trường tài chính VN & quốc tế), global (thế giới + crypto + dầu/vàng TG).",
        }
    },
}


CATEGORY_DISPLAY_MAP: Dict[str, str] = {
    "home": "nổi bật",
    "thoi_su": "thời sự",
    "chinh_tri": "chính trị",
    "xa_hoi": "xã hội",
    "doi_song": "đời sống",
    "the_gioi": "thế giới",
    "kinh_te": "kinh tế",
    "vi_mo": "kinh tế vĩ mô",
    "chung_khoan": "chứng khoán",
    "tai_chinh": "tài chính",
    "doanh_nghiep": "doanh nghiệp",
    "bat_dong_san": "bất động sản",
}


def _format_articles_for_voice(articles: List[Dict[str, Any]], header: str, include_detail: bool = False) -> str:
    lines: List[str] = []
    for idx, art in enumerate(articles, start=1):
        src_label = "Vtv" if "vtv" in str(art.get("source", "")).lower() else "CafeF"
        title = art.get("title", "").rstrip(".")
        detail = art.get("detail") if include_detail else None
        if detail:
            lines.append(f"Tin {idx} từ {src_label}: {title}. Nội dung chính: {detail}")
        else:
            lines.append(f"Tin {idx} từ {src_label}: {title}")
    return normalize_for_tts(f"{header}: " + "; ".join(lines) + ".")


class NewsBriefingService:
    """Điều phối tra cứu tin tức RSS, tìm kiếm bài viết và điểm tin tổng hợp hàng ngày."""

    def __init__(
        self,
        http_client: ManagedHTTPClient,
        cache: TTLCache,
        market_service: Optional[MarketLookupService] = None,
    ) -> None:
        self.news = NewsRSSProvider(http_client, cache)
        self.search = WebSearchFallbackProvider(http_client, cache, self.news)
        self.market = market_service or MarketLookupService(http_client, cache)

    async def execute_news(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Thực thi tool vn_news_briefing."""
        source = str(arguments.get("source") or "all").strip().lower()
        if source not in ("vtv", "cafef", "all"):
            source = "all"
        category = arguments.get("category")
        query = (arguments.get("query") or "").strip()
        limit = int(arguments.get("limit") or 5)
        include_detail = bool(arguments.get("include_detail", False))

        if query:
            res = await self.search.search(query=query, source=source, limit=limit)
            if not res.get("success"):
                return res
            if include_detail and res["articles"]:
                top = res["articles"][0]
                det = await self.news.fetch_article_detail(top["url"], top["source"])
                if det:
                    top["detail"] = det
            res["voice_text"] = _format_articles_for_voice(
                res["articles"],
                header=f"Kết quả tìm tin về {query}",
                include_detail=include_detail,
            )
            return res

        res = await self.news.get_headlines(
            source=source,
            category=category,
            limit=limit,
            include_detail=include_detail,
        )
        if not res.get("success"):
            return res

        raw_cat = str(res.get("category") or "home").strip().lower()
        cat_label = CATEGORY_DISPLAY_MAP.get(raw_cat, raw_cat.replace("_", " "))
        res["voice_text"] = _format_articles_for_voice(
            res["articles"],
            header=f"Điểm tin {cat_label} mới nhất",
            include_detail=include_detail,
        )
        return res

    async def execute_digest(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Thực thi tool vn_daily_digest: tổng hợp song song tin nóng VTV + CafeF + Thị trường (< 3s)."""
        focus = str(arguments.get("focus") or "all").strip().lower()
        if focus not in ("all", "news", "finance", "global"):
            focus = "all"

        tasks = []
        task_names = []

        if focus in ("all", "news"):
            tasks.append(self.news.get_headlines(source="vtv", category="home", limit=2))
            task_names.append("vtv_top")
            tasks.append(self.news.get_headlines(source="cafef", category="vi_mo", limit=2))
            task_names.append("cafef_macro")
        elif focus == "global":
            tasks.append(self.news.get_headlines(source="vtv", category="the_gioi", limit=2))
            task_names.append("vtv_world")

        if focus in ("all", "finance"):
            tasks.append(self.market.execute({"asset_type": "overview"}))
            task_names.append("market_overview")
        elif focus == "global":
            tasks.append(self.market.execute({"asset_type": "oil_brent"}))
            task_names.append("oil_brent")
            tasks.append(self.market.execute({"asset_type": "world_gold"}))
            task_names.append("world_gold")
            tasks.append(self.market.execute({"asset_type": "crypto", "symbol": "BTC"}))
            task_names.append("bitcoin")
            tasks.append(self.market.execute({"asset_type": "forex"}))
            task_names.append("usd_vnd")

        raw_results = await asyncio.gather(*tasks, return_exceptions=True)
        bundle: Dict[str, Any] = {}
        parts: List[str] = []

        for name, res in zip(task_names, raw_results):
            if isinstance(res, Exception) or not isinstance(res, dict) or not res.get("success"):
                continue
            bundle[name] = res
            if "articles" in res:
                label = "Thời sự Vtv" if "vtv" in name else "Kinh tế CafeF"
                titles = [a["title"].rstrip(".") for a in res["articles"][:2]]
                parts.append(f"{label}: " + "; ".join(titles))
            elif res.get("voice_text"):
                parts.append(res["voice_text"].rstrip("."))

        if not parts:
            return {
                "success": False,
                "focus": focus,
                "error": "DIGEST_UNAVAILABLE",
                "voice_text": "Hiện chưa tổng hợp được bản tin và số liệu thị trường, bạn thử lại sau nhé.",
            }

        voice = normalize_for_tts("Bản tin tổng hợp hôm nay. " + ". ".join(parts) + ".")
        return {
            "success": True,
            "focus": focus,
            "bundle": bundle,
            "voice_text": voice,
        }


def register_news_tools(
    registry: ToolRegistry,
    http_client: ManagedHTTPClient,
    cache: TTLCache,
    market_service: Optional[MarketLookupService] = None,
) -> NewsBriefingService:
    """Đăng ký 2 tool vn_news_briefing và vn_daily_digest vào ToolRegistry."""
    service = NewsBriefingService(http_client=http_client, cache=cache, market_service=market_service)
    registry.register(
        name="vn_news_briefing",
        description=(
            "Tra cứu tin tức thời sự, đời sống, chính trị, xã hội, thế giới từ VTV.vn và "
            "tin kinh tế vĩ mô, chứng khoán, tài chính mới nhất từ CafeF.vn; hỗ trợ tìm kiếm theo từ khóa."
        ),
        input_schema=NEWS_BRIEFING_SCHEMA,
        handler=service.execute_news,
    )
    registry.register(
        name="vn_daily_digest",
        description=(
            "Điểm tin nhanh tổng hợp trong 1 câu hỏi gồm tin nóng VTV, vĩ mô CafeF, "
            "VN-Index, giá vàng, xăng E10, dầu Brent, Bitcoin và tỷ giá USD/VND."
        ),
        input_schema=DAILY_DIGEST_SCHEMA,
        handler=service.execute_digest,
    )
    return service
