"""Chuẩn hóa văn bản đầu ra thân thiện cho bộ tổng hợp giọng nói VieNeuTTS.

Nguyên tắc bắt buộc:
- Loại bỏ HTML, URL dài, Markdown bảng biểu/ký tự thừa.
- Tuyệt đối không để tên riêng, thương hiệu, tiền mã hóa, chỉ số hoặc đơn vị ở dạng
  IN HOA TOÀN BỘ (ALL-CAPS) vì VieNeuTTS sẽ đánh vần từng chữ cái (vd BITCOIN -> B-I-T-C-O-I-N).
"""

from __future__ import annotations

import html
import re
from typing import Dict

# Từ điển ánh xạ cụm ALL-CAPS / ký hiệu hay gặp sang dạng đọc tự nhiên cho VieNeuTTS
PROPER_NOUN_READABLE_MAP: Dict[str, str] = {
    "BITCOIN": "Bitcoin",
    "ETHEREUM": "Ethereum",
    "SOLANA": "Solana",
    "SUNHOUSE": "Sunhouse",
    "VIETCOMBANK": "Vietcombank",
    "TECHCOMBANK": "Techcombank",
    "VINAMILK": "Vinamilk",
    "VINGROUP": "Vingroup",
    "VINHOMES": "Vinhomes",
    "PETROLIMEX": "Petrolimex",
    "CAFEF": "CafeF",
    "BRENT": "Brent",
    "VNINDEX": "Vn Index",
    "VN-INDEX": "Vn Index",
    "VN30": "Vn 30",
    "HNX-INDEX": "Hnx Index",
    "HNXINDEX": "Hnx Index",
    "UPCOM-INDEX": "Upcom Index",
    "UPCOM": "Upcom",
    "USD/VND": "đô la Mỹ trên đồng",
    "BTC/USD": "Bitcoin theo đô la Mỹ",
    "BTC/VND": "Bitcoin theo tiền Việt",
    "USD": "đô la Mỹ",
    "VND": "đồng",
    "VNĐ": "đồng",
    "USDT": "đô la Mỹ",
    "OIL_BRENT": "dầu Brent",
    "OIL_WTI": "dầu WTI",
}

_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MD_RE = re.compile(r"(\*\*|__|`+|#{1,6}\s*)")
_SPACE_RE = re.compile(r"\s+")
_SPACE_BEFORE_PUNCT_RE = re.compile(r"\s+([,.;:!?])")
_MISSING_SPACE_AFTER_PUNCT_RE = re.compile(r"([,;!?])([^\s\d])")
_UPPER_WORD_RE = re.compile(r"\b[A-ZÀÁÂÃÈÉÊÌÍÒÓÔÕÙÚĂĐĨŨƠƯẠẢẤẦẨẪẬẮẰẲẴẶẸẺẼẾỀỂỄỆỈỊỌỎỐỒỔỖỘỚỜỞỠỢỤỦỨỪỬỮỰỲÝỶỸỴ]{4,}\b")


def strip_html_and_urls(text: str) -> str:
    """Loại bỏ HTML tag, entity, Markdown và URL dài khỏi văn bản."""
    if not text:
        return ""
    cleaned = html.unescape(str(text))
    cleaned = _HTML_TAG_RE.sub(" ", cleaned)
    cleaned = _URL_RE.sub(" ", cleaned)
    cleaned = _MD_RE.sub("", cleaned)
    return _SPACE_RE.sub(" ", cleaned).strip()


def _lowercase_shouty_headline(text: str) -> str:
    """Nếu tiêu đề/câu bị viết hoa toàn bộ (>65% từ >=2 ký tự là in hoa), hạ về câu thường."""
    words = [w for w in text.split() if any(ch.isalpha() for ch in w)]
    if len(words) < 3:
        return text
    alpha_words = ["".join(ch for ch in w if ch.isalpha()) for w in words]
    alpha_words = [w for w in alpha_words if len(w) >= 2]
    if not alpha_words:
        return text
    upper_count = sum(1 for w in alpha_words if w.isupper())
    if upper_count / len(alpha_words) >= 0.65:
        lowered = text.lower()
        return lowered[0].upper() + lowered[1:] if lowered else lowered
    return text


def normalize_for_tts(text: str) -> str:
    """Chuẩn hóa text cho VieNeuTTS: sạch HTML/URL, đúng khoảng trắng dấu câu và chống ALL-CAPS."""
    cleaned = strip_html_and_urls(text)
    if not cleaned:
        return ""

    cleaned = _lowercase_shouty_headline(cleaned)

    # Thay thế các cụm định danh & tiền tệ phổ biến trước
    # Sắp xếp key dài trước để tránh khớp lồng nhau (vd VN-INDEX trước VN)
    for token in sorted(PROPER_NOUN_READABLE_MAP.keys(), key=len, reverse=True):
        replacement = PROPER_NOUN_READABLE_MAP[token]
        pattern = re.compile(rf"(?<!\w){re.escape(token)}(?!\w)")
        cleaned = pattern.sub(replacement, cleaned)

    # Bất kỳ từ đơn >= 4 chữ cái nào còn ở dạng IN HOA TOÀN BỘ đều hạ về Viết hoa chữ đầu
    cleaned = _UPPER_WORD_RE.sub(lambda m: m.group(0).capitalize(), cleaned)

    # Chuẩn hóa dấu câu & khoảng trắng tiếng Việt
    cleaned = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", cleaned)
    cleaned = _MISSING_SPACE_AFTER_PUNCT_RE.sub(r"\1 \2", cleaned)
    return _SPACE_RE.sub(" ", cleaned).strip()


def format_vi_decimal(amount: float, decimals: int = 2) -> str:
    """Định dạng số theo chuẩn Việt Nam ('.' phân cách nghìn, ',' phân cách thập phân)."""
    raw = f"{amount:,.{decimals}f}"
    return raw.replace(",", "_").replace(".", ",").replace("_", ".")


def format_vnd_number(amount: float) -> str:
    """Đọc số tiền VND ngắn gọn dễ nghe cho loa (vd 25650 -> '25.650 đồng')."""
    rounded = int(round(amount))
    return f"{rounded:,}".replace(",", ".") + " đồng"


def format_usd_number(amount: float) -> str:
    """Đọc số tiền USD tự nhiên cho loa (không dùng ký hiệu ALL-CAPS 'USD')."""
    if amount >= 1000:
        return f"{amount:,.0f}".replace(",", ".") + " đô la Mỹ"
    return format_vi_decimal(amount, 2) + " đô la Mỹ"
