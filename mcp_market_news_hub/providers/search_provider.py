"""Provider tìm kiếm bài viết theo từ khóa trên VTV.vn & CafeF.vn (RSS nội bộ + Google News RSS fallback)."""

from __future__ import annotations

import asyncio
import logging
import re
import urllib.parse
from typing import Any, Dict, List

from config.sources import CACHE_TTL_SECONDS, CAFEF_RSS_FEEDS, SEARCH_RSS_TEMPLATES, VTV_RSS_FEEDS
from core.cache import TTLCache
from core.http_client import ManagedHTTPClient
from providers.news_provider import NewsRSSProvider, deduplicate_articles, parse_rss_xml, strip_accents

logger = logging.getLogger("SearchProvider")

_STOPWORDS = {"tin", "tuc", "moi", "nhat", "hom", "nay", "ve", "cua", "cho", "tren", "vtv", "cafef"}


def _extract_tokens(query: str) -> List[str]:
    norm = re.sub(r"[^a-z0-9\s]", " ", strip_accents(query).lower())
    tokens = [t for t in norm.split() if len(t) >= 2 and t not in _STOPWORDS]
    return tokens or norm.split()


def _score_article(article: Dict[str, Any], tokens: List[str], full_norm_query: str) -> int:
    haystack = strip_accents(f"{article.get('title', '')} {article.get('summary', '')}").lower()
    if full_norm_query and full_norm_query in haystack:
        return len(tokens) + 5
    return sum(1 for tok in tokens if tok in haystack)


class WebSearchFallbackProvider:
    """Tìm kiếm tin tức theo từ khóa: ưu tiên lọc nhanh RSS cache, thiếu mới gọi Google News RSS."""

    def __init__(
        self,
        http_client: ManagedHTTPClient,
        cache: TTLCache,
        news_provider: NewsRSSProvider,
    ) -> None:
        self.http = http_client
        self.cache = cache
        self.news = news_provider

    async def _search_local_rss(self, query: str, source: str, limit: int) -> List[Dict[str, Any]]:
        src = (source or "all").strip().lower()
        target_feeds: List[tuple[str, str]] = []
        if src in ("vtv", "all"):
            for cat in ("home", "the_gioi", "kinh_te", "doi_song", "xa_hoi"):
                target_feeds.append(("vtv", VTV_RSS_FEEDS[cat]))
        if src in ("cafef", "all"):
            for cat in ("home", "vi_mo", "chung_khoan", "tai_chinh", "bat_dong_san"):
                target_feeds.append(("cafef", CAFEF_RSS_FEEDS[cat]))

        batches = await asyncio.gather(
            *[self.news.fetch_feed(s, u) for s, u in target_feeds],
            return_exceptions=True,
        )
        pool: List[Dict[str, Any]] = []
        for batch in batches:
            if not isinstance(batch, Exception):
                pool.extend(batch)

        tokens = _extract_tokens(query)
        if not tokens:
            return deduplicate_articles(pool, limit=limit)

        full_norm = " ".join(tokens)
        scored: List[tuple[int, Dict[str, Any]]] = []
        min_score = max(1, (len(tokens) + 1) // 2) if len(tokens) >= 2 else 1

        for art in deduplicate_articles(pool, limit=120):
            sc = _score_article(art, tokens, full_norm)
            if sc >= min_score:
                scored.append((sc, art))

        scored.sort(key=lambda pair: (pair[0], pair[1].get("published_ts", 0.0)), reverse=True)
        return [art for _, art in scored[:limit]]

    async def _search_google_news_rss(self, query: str, source: str, limit: int) -> List[Dict[str, Any]]:
        src = source if source in SEARCH_RSS_TEMPLATES else "all"
        encoded_q = urllib.parse.quote_plus(query.strip())
        url = SEARCH_RSS_TEMPLATES[src].format(query=encoded_q)
        cache_key = f"gnews_search:{src}:{query.strip().lower()}"

        async def _load() -> List[Dict[str, Any]]:
            xml_text = await self.http.get_text(url, source="google_news_rss")
            # Google News RSS hay gắn ' - VTV.vn' / ' - CafeF' ở cuối title -> làm sạch gọn
            items = parse_rss_xml(xml_text, source_name=f"search_{src}", limit=limit + 3)
            for it in items:
                it["title"] = re.sub(r"\s*[-|]\s*(?:VTV|CafeF|Thời báo VTV).*$", "", it["title"], flags=re.I).strip()
            return items[:limit]

        try:
            res, _ = await self.cache.get_or_load(cache_key, CACHE_TTL_SECONDS["web_search"], _load)
            return list(res)
        except Exception as exc:
            logger.warning(f"Google News RSS search lỗi cho '{query}': {exc}")
            return []

    async def search(self, query: str, source: str = "all", limit: int = 5) -> Dict[str, Any]:
        """Tìm kiếm bài viết theo từ khóa trên VTV & CafeF."""
        q_clean = (query or "").strip()
        if not q_clean:
            return await self.news.get_headlines(source=source, limit=limit)

        capped_limit = max(1, min(limit, 8))
        local_matches = await self._search_local_rss(q_clean, source=source, limit=capped_limit)
        if len(local_matches) >= min(2, capped_limit):
            return {
                "success": True,
                "source": source,
                "search_mode": "rss_cache_match",
                "query": q_clean,
                "articles": local_matches,
            }

        # Bổ sung bằng tìm kiếm trực tuyến Google News RSS site:vtv.vn / site:cafef.vn
        online_matches = await self._search_google_news_rss(q_clean, source=source, limit=capped_limit)
        merged = deduplicate_articles(local_matches + online_matches, limit=capped_limit)
        if merged:
            return {
                "success": True,
                "source": source,
                "search_mode": "online_search_fallback",
                "query": q_clean,
                "articles": merged,
            }

        return {
            "success": False,
            "source": source,
            "query": q_clean,
            "articles": [],
            "error": "SEARCH_NO_RESULTS",
            "voice_text": f"Không tìm thấy tin tức phù hợp với từ khóa '{q_clean}' trên Vtv hoặc CafeF lúc này.",
        }
