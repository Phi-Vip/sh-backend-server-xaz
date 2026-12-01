"""Provider đọc tin tức thời sự (VTV.vn) & kinh tế vĩ mô (CafeF.vn) qua RSS 2.0 XML."""

from __future__ import annotations

import asyncio
import email.utils
import logging
import re
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from bs4 import BeautifulSoup

from config.sources import CACHE_TTL_SECONDS, CAFEF_RSS_FEEDS, VTV_RSS_FEEDS
from core.cache import TTLCache
from core.http_client import ManagedHTTPClient
from core.tts_formatter import normalize_for_tts, strip_html_and_urls

logger = logging.getLogger("NewsProvider")
VN_TZ = timezone(timedelta(hours=7))

_CATEGORY_ALIASES: Dict[str, str] = {
    "thoi su": "thoi_su",
    "chinh tri": "chinh_tri",
    "xa hoi": "xa_hoi",
    "doi song": "doi_song",
    "the gioi": "the_gioi",
    "quoc te": "quoc_te",
    "kinh te": "kinh_te",
    "vi mo": "vi_mo",
    "chung khoan": "chung_khoan",
    "tai chinh": "tai_chinh",
    "doanh nghiep": "doanh_nghiep",
    "bat dong san": "bat_dong_san",
    "thi truong": "thi_truong",
    "phap luat": "phap_luat",
    "cong nghe": "cong_nghe",
    "giao duc": "giao_duc",
    "y te": "y_te",
    "tong hop": "home",
    "noi bat": "home",
    "moi nhat": "home",
}


def strip_accents(text: str) -> str:
    s = unicodedata.normalize("NFD", text or "")
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    return s.replace("đ", "d").replace("Đ", "D")


def normalize_category_key(raw_category: Optional[str]) -> str:
    """Chuẩn hóa tên chuyên mục sang key của VTV/CafeF RSS."""
    if not raw_category:
        return "home"
    norm = re.sub(r"[^a-z0-9\s_]", " ", strip_accents(raw_category).lower())
    norm = re.sub(r"[\s_]+", " ", norm).strip()
    if norm in _CATEGORY_ALIASES:
        return _CATEGORY_ALIASES[norm]
    return norm.replace(" ", "_") or "home"


def _parse_pub_date(raw_date: str) -> tuple[float, str]:
    if not raw_date or not raw_date.strip():
        return 0.0, ""
    try:
        dt = email.utils.parsedate_to_datetime(raw_date.strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=VN_TZ)
        dt_vn = dt.astimezone(VN_TZ)
        return dt_vn.timestamp(), dt_vn.strftime("%H:%M %d/%m/%Y")
    except Exception:
        return 0.0, raw_date.strip()[:25]


def _dedup_title_key(title: str) -> str:
    norm = re.sub(r"[^a-z0-9\s]", "", strip_accents(title).lower())
    return re.sub(r"\s+", " ", norm).strip()


def parse_rss_xml(xml_text: str, source_name: str, limit: int = 10) -> List[Dict[str, Any]]:
    """Parse RSS 2.0 XML thành danh sách bài viết chuẩn hóa, sắp xếp mới nhất và khử trùng."""
    cleaned_xml = (xml_text or "").lstrip("\ufeff \t\r\n")
    if not cleaned_xml:
        return []

    root = ET.fromstring(cleaned_xml)
    seen_keys = set()
    articles: List[Dict[str, Any]] = []

    for item in root.findall(".//item"):
        raw_title = item.findtext("title") or ""
        title = normalize_for_tts(raw_title)
        if not title:
            continue

        dkey = _dedup_title_key(title)
        if not dkey or dkey in seen_keys:
            continue
        seen_keys.add(dkey)

        raw_desc = item.findtext("description") or ""
        summary = normalize_for_tts(raw_desc)
        if len(summary) > 220:
            summary = summary[:217].rsplit(" ", 1)[0] + "..."

        link = (item.findtext("link") or "").strip()
        pub_ts, pub_str = _parse_pub_date(item.findtext("pubDate") or "")

        articles.append(
            {
                "title": title,
                "summary": summary,
                "url": link,
                "source": source_name,
                "published_ts": pub_ts,
                "published_at": pub_str,
            }
        )

    articles.sort(key=lambda x: x["published_ts"], reverse=True)
    return articles[: max(1, limit)]


def deduplicate_articles(articles: List[Dict[str, Any]], limit: int) -> List[Dict[str, Any]]:
    """Gộp nhiều feed RSS, sắp xếp mới nhất trước và loại bỏ tiêu đề trùng."""
    seen = set()
    unique: List[Dict[str, Any]] = []
    for art in sorted(articles, key=lambda x: x.get("published_ts", 0.0), reverse=True):
        dkey = _dedup_title_key(art.get("title", ""))
        if not dkey or dkey in seen:
            continue
        seen.add(dkey)
        unique.append(art)
        if len(unique) >= limit:
            break
    return unique


class NewsRSSProvider:
    """Provider lấy tin tức từ VTV.vn & CafeF.vn và trích lọc nội dung chi tiết khi cần."""

    def __init__(self, http_client: ManagedHTTPClient, cache: TTLCache) -> None:
        self.http = http_client
        self.cache = cache

    def _resolve_feeds(self, source: str, category_key: str) -> List[tuple[str, str]]:
        src = (source or "all").strip().lower()
        feeds: List[tuple[str, str]] = []

        if src in ("vtv", "all"):
            if category_key in VTV_RSS_FEEDS:
                feeds.append(("vtv", VTV_RSS_FEEDS[category_key]))
            elif category_key in ("vi_mo", "tai_chinh", "chung_khoan", "doanh_nghiep", "bat_dong_san"):
                feeds.append(("vtv", VTV_RSS_FEEDS["kinh_te"]))
            elif category_key == "quoc_te":
                feeds.append(("vtv", VTV_RSS_FEEDS["the_gioi"]))
            else:
                feeds.append(("vtv", VTV_RSS_FEEDS["home"]))

        if src in ("cafef", "all"):
            if category_key in CAFEF_RSS_FEEDS:
                feeds.append(("cafef", CAFEF_RSS_FEEDS[category_key]))
            elif category_key in ("thoi_su", "chinh_tri", "phap_luat", "cong_nghe", "giao_duc", "y_te"):
                if src == "cafef":
                    feeds.append(("cafef", CAFEF_RSS_FEEDS["home"]))
            elif category_key == "the_gioi":
                feeds.append(("cafef", CAFEF_RSS_FEEDS["quoc_te"]))
            elif category_key == "kinh_te":
                feeds.append(("cafef", CAFEF_RSS_FEEDS["vi_mo"]))
            else:
                feeds.append(("cafef", CAFEF_RSS_FEEDS["home"]))

        return feeds

    async def fetch_feed(self, source_name: str, url: str) -> List[Dict[str, Any]]:
        """Tải và parse 1 RSS feed có cache TTL + Single-Flight."""
        cache_key = f"rss:{source_name}:{url}"

        async def _load() -> List[Dict[str, Any]]:
            xml_text = await self.http.get_text(url, source=f"{source_name}_rss")
            return parse_rss_xml(xml_text, source_name=source_name, limit=25)

        items, _ = await self.cache.get_or_load(cache_key, CACHE_TTL_SECONDS["news_rss"], _load)
        return list(items)

    async def fetch_article_detail(self, url: str, source_name: str) -> str:
        """Tải nội dung chính (3-4 câu đầu) của 1 bài báo để tóm tắt sâu."""
        if not url or not url.startswith("http"):
            return ""
        cache_key = f"article_detail:{url}"

        async def _load() -> str:
            html_text = await self.http.get_text(url, source=f"{source_name}_article", timeout_sec=2.0)
            soup = BeautifulSoup(html_text, "html.parser")
            container = (
                soup.select_one("div.detail-content, div#main-detail-body, div.ta-justify, article")
                or soup
            )
            sentences: List[str] = []
            for p in container.find_all("p"):
                txt = strip_html_and_urls(p.get_text(" ", strip=True))
                if len(txt) < 45:
                    continue
                low = txt.lower()
                if any(skip in low for skip in ("xem thêm", "theo dõi vtv", "tin liên quan", "ảnh:")):
                    continue
                sentences.append(normalize_for_tts(txt))
                if len(sentences) >= 3:
                    break
            joined = " ".join(sentences)
            if len(joined) > 480:
                joined = joined[:477].rsplit(" ", 1)[0] + "..."
            return joined

        try:
            detail, _ = await self.cache.get_or_load(cache_key, CACHE_TTL_SECONDS["news_rss"], _load)
            return str(detail)
        except Exception as exc:
            logger.warning(f"Không trích xuất được chi tiết bài {url[:60]}: {exc}")
            return ""

    async def get_headlines(
        self,
        source: str = "all",
        category: Optional[str] = None,
        limit: int = 5,
        include_detail: bool = False,
    ) -> Dict[str, Any]:
        """Lấy danh sách tin mới nhất từ VTV / CafeF theo chuyên mục."""
        cat_key = normalize_category_key(category)
        feeds = self._resolve_feeds(source, cat_key)
        if not feeds:
            feeds = [("vtv", VTV_RSS_FEEDS["home"])]

        results = await asyncio.gather(
            *[self.fetch_feed(src_name, url) for src_name, url in feeds],
            return_exceptions=True,
        )

        collected: List[Dict[str, Any]] = []
        used_sources: List[str] = []
        for (src_name, _), res in zip(feeds, results):
            if isinstance(res, Exception):
                logger.warning(f"Lỗi đọc RSS {src_name} ({cat_key}): {res}")
                continue
            collected.extend(res)
            if src_name not in used_sources:
                used_sources.append(src_name)

        top_articles = deduplicate_articles(collected, limit=max(1, min(limit, 8)))
        if not top_articles:
            return {
                "success": False,
                "source": source,
                "category": cat_key,
                "articles": [],
                "error": "NEWS_UNAVAILABLE",
                "voice_text": "Hiện chưa tải được tin tức mới từ các nguồn, bạn thử lại sau nhé.",
            }

        if include_detail:
            top_n = top_articles[:2]
            details = await asyncio.gather(
                *[self.fetch_article_detail(a["url"], a["source"]) for a in top_n]
            )
            for art, det in zip(top_n, details):
                if det:
                    art["detail"] = det

        return {
            "success": True,
            "source": "+".join(used_sources),
            "category": cat_key,
            "articles": top_articles,
        }
