"""Contract nguồn dữ liệu thực tế đã kiểm chứng cho MCP Market & News Hub (Port 8006).

Mỗi nhóm dữ liệu định nghĩa rõ nguồn chính (Primary) và nguồn dự phòng (Fallback),
TTL Cache phân tầng, cùng bảng ánh xạ giọng nói STT tiếng Việt sang mã chuẩn.
"""

from __future__ import annotations

from typing import Dict, List


SERVER_PORT: int = 8006
SERVER_NAME: str = "VN-Market-News-MCP-Hub"
SERVER_VERSION: str = "1.0.0"
DEFAULT_HTTP_TIMEOUT_SEC: float = 2.5
CIRCUIT_BREAKER_THRESHOLD: int = 3
CIRCUIT_BREAKER_COOLDOWN_SEC: float = 30.0

DEFAULT_HEADERS: Dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
}

# TTL Cache (giây) phân tầng theo chu kỳ biến động thực tế
CACHE_TTL_SECONDS: Dict[str, int] = {
    "fuel": 1800,           # Giá xăng dầu VN: 30 phút
    "news_rss": 240,        # Tin tức RSS VTV/CafeF: 4 phút
    "web_search": 300,      # Tìm kiếm bài viết: 5 phút
    "gold_vn": 180,         # Giá vàng trong nước: 3 phút
    "forex": 180,           # Tỷ giá USD/VND: 3 phút
    "crypto": 20,           # Crypto (BTC, ETH, SOL): 20 giây
    "commodity_global": 30, # Dầu Brent/WTI, Vàng/Bạc thế giới: 30 giây
    "stock_in_hours": 20,   # Chứng khoán VN trong giờ giao dịch (09:00-15:00 T2-T6): 20 giây
    "stock_off_hours": 600, # Chứng khoán VN ngoài giờ: 10 phút
}

# 1. Nguồn Tin tức RSS chính thức đã kiểm chứng HTTP 200
VTV_RSS_FEEDS: Dict[str, str] = {
    "home": "https://vtv.vn/rss/home.rss",
    "thoi_su": "https://vtv.vn/rss/home.rss",  # vtv.vn/rss/thoi-su.rss trả 404 -> dùng home.rss + xa-hoi.rss
    "chinh_tri": "https://vtv.vn/rss/chinh-tri.rss",
    "xa_hoi": "https://vtv.vn/rss/xa-hoi.rss",
    "doi_song": "https://vtv.vn/rss/doi-song.rss",
    "the_gioi": "https://vtv.vn/rss/the-gioi.rss",
    "kinh_te": "https://vtv.vn/rss/kinh-te.rss",
    "phap_luat": "https://vtv.vn/rss/phap-luat.rss",
    "cong_nghe": "https://vtv.vn/rss/cong-nghe.rss",
    "giao_duc": "https://vtv.vn/rss/giao-duc.rss",
    "y_te": "https://vtv.vn/rss/y-te.rss",
}

CAFEF_RSS_FEEDS: Dict[str, str] = {
    "home": "https://cafef.vn/home.rss",
    "vi_mo": "https://cafef.vn/vi-mo-dau-tu.rss",
    "chung_khoan": "https://cafef.vn/thi-truong-chung-khoan.rss",
    "tai_chinh": "https://cafef.vn/tai-chinh-ngan-hang.rss",
    "quoc_te": "https://cafef.vn/tai-chinh-quoc-te.rss",
    "doanh_nghiep": "https://cafef.vn/doanh-nghiep.rss",
    "bat_dong_san": "https://cafef.vn/bat-dong-san.rss",
    "thi_truong": "https://cafef.vn/thi-truong.rss",
    "xa_hoi": "https://cafef.vn/xa-hoi.rss",
    "doi_song": "https://cafef.vn/song.rss",
}

# 2. Nguồn Tìm kiếm Web Fallback (Google News RSS theo domain)
SEARCH_RSS_TEMPLATES: Dict[str, str] = {
    "vtv": "https://news.google.com/rss/search?q=site:vtv.vn+{query}&hl=vi&gl=VN&ceid=VN:vi",
    "cafef": "https://news.google.com/rss/search?q=site:cafef.vn+{query}&hl=vi&gl=VN&ceid=VN:vi",
    "all": "https://news.google.com/rss/search?q=(site:vtv.vn+OR+site:cafef.vn)+{query}&hl=vi&gl=VN&ceid=VN:vi",
}

# 3. Nguồn Chứng khoán & Chỉ số VN (Primary: VNDirect finfo-api + Fallback: CafeF PriceHistory / VPS)
VN_STOCK_ENDPOINTS: Dict[str, str] = {
    "vndirect_stock": "https://api-finfo.vndirect.com.vn/v4/stock_prices?sort=date&size=1&q=code:{symbol}",
    "vndirect_index": "https://api-finfo.vndirect.com.vn/v4/vnmarket_prices?sort=date&size=1&q=code:{symbol}",
    "cafef_history": "https://cafef.vn/du-lieu/Ajax/PageNew/DataHistory/PriceHistory.ashx?Symbol={symbol}&PageIndex=1&PageSize=2",
    "vps_stock_fallback": "https://bgapidatafeed.vps.com.vn/getliststockdata/{symbol}",
}

# 4. Nguồn Giá vàng & Xăng dầu trong nước
VN_GOLD_ENDPOINTS: Dict[str, str] = {
    "pnj_json": "https://edge-api.pnj.io/ecom-frontend/v1/get-gold-price?zone=00",
    "cafef_gold_ssr": "https://cafef.vn/du-lieu/gia-vang-hom-nay/trong-nuoc.chn",
    "webgia_sjc_fallback": "https://webgia.com/gia-vang/sjc/",
}

VN_FUEL_ENDPOINTS: Dict[str, str] = {
    "webgia_petrolimex": "https://webgia.com/gia-xang-dau/petrolimex/",
    "24h_fuel_fallback": "https://www.24h.com.vn/gia-xang-dau-hom-nay-c425e3422.html",
}

# 5. Nguồn Crypto (BTC, ETH, SOL, ...)
CRYPTO_ENDPOINTS: Dict[str, str] = {
    "binance_ticker": "https://api.binance.com/api/v3/ticker/24hr?symbol={pair}",
    "binance_batch": "https://api.binance.com/api/v3/ticker/24hr?symbols={pairs_json}",
    "coingecko_simple": (
        "https://api.coingecko.com/api/v3/simple/price"
        "?ids={ids}&vs_currencies=usd,vnd&include_24hr_change=true"
    ),
}

CRYPTO_SYMBOL_MAP: Dict[str, Dict[str, str]] = {
    "BTC": {"binance": "BTCUSDT", "coingecko": "bitcoin", "name_vi": "Bitcoin"},
    "ETH": {"binance": "ETHUSDT", "coingecko": "ethereum", "name_vi": "Ethereum"},
    "SOL": {"binance": "SOLUSDT", "coingecko": "solana", "name_vi": "Solana"},
    "BNB": {"binance": "BNBUSDT", "coingecko": "binancecoin", "name_vi": "BNB"},
    "XRP": {"binance": "XRPUSDT", "coingecko": "ripple", "name_vi": "Ripple XRP"},
}

# 6. Nguồn Hàng hóa Thế giới & Tỷ giá USD/VND
GLOBAL_COMMODITY_ENDPOINTS: Dict[str, str] = {
    "tradingview_global_scan": "https://scanner.tradingview.com/global/scan",
    "yahoo_chart": "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1d&range=2d",
    "webgia_world_fallback": "https://webgia.com/gia-xang-dau/petrolimex/",
    "webgia_fx_vcb": "https://webgia.com/ty-gia/vietcombank/",
}

GLOBAL_ASSET_SYMBOLS: Dict[str, Dict[str, str]] = {
    "OIL_BRENT": {"tradingview": "ICEEUR:BRN1!", "yahoo": "BZ=F", "unit": "USD/thùng", "name_vi": "Dầu thô Brent"},
    "OIL_WTI": {"tradingview": "NYMEX:CL1!", "yahoo": "CL=F", "unit": "USD/thùng", "name_vi": "Dầu thô WTI"},
    "WORLD_GOLD": {"yahoo": "GC=F", "unit": "USD/ounce", "name_vi": "Vàng thế giới"},
    "WORLD_SILVER": {"yahoo": "SI=F", "unit": "USD/ounce", "name_vi": "Bạc thế giới"},
    "USD_VND": {"yahoo": "USDVND=X", "unit": "VND/USD", "name_vi": "Tỷ giá USD/VND"},
}

# 7. Bảng ánh xạ từ khóa STT giọng nói tiếng Việt -> Mã chuẩn
VOICE_ALIAS_MAP: Dict[str, str] = {
    # Cổ phiếu VN hay gặp & hay nhận nhầm STT
    "fpt": "FPT",
    "ep pe te": "FPT",
    "hoa phat": "HPG",
    "hpg": "HPG",
    "vietcombank": "VCB",
    "vo co be": "VCB",
    "vcb": "VCB",
    "vinamilk": "VNM",
    "vnm": "VNM",
    "vingroup": "VIC",
    "vic": "VIC",
    "vinhomes": "VHM",
    "vhm": "VHM",
    "techcombank": "TCB",
    "tcb": "TCB",
    "mb bank": "MBB",
    "mbb": "MBB",
    "bidv": "BID",
    "bid": "BID",
    "masan": "MSN",
    "msn": "MSN",
    "the gioi di dong": "MWG",
    "mwg": "MWG",
    "ssi": "SSI",
    "vndirect": "VND",
    "acb": "ACB",
    "vpbank": "VPB",
    "gas": "GAS",
    "pv gas": "GAS",
    "sabeco": "SAB",
    "vietjet": "VJC",
    # Chỉ số VN
    "vnindex": "VNINDEX",
    "vn index": "VNINDEX",
    "hnxindex": "HNX",
    "hnx index": "HNX",
    "upcom": "UPCOM",
    # Crypto & Hàng hóa thế giới
    "bitcoin": "BTC",
    "bit coi": "BTC",
    "btc": "BTC",
    "ethereum": "ETH",
    "e the ri um": "ETH",
    "eth": "ETH",
    "solana": "SOL",
    "so la na": "SOL",
    "sol": "SOL",
    "brent": "OIL_BRENT",
    "dau brent": "OIL_BRENT",
    "dau bo ren": "OIL_BRENT",
    "dau tho": "OIL_BRENT",
    "dau the gioi": "OIL_BRENT",
    "gia dau": "OIL_BRENT",
    "gia dau the gioi": "OIL_BRENT",
    "gia giau the gioi": "OIL_BRENT",
    "giau the gioi": "OIL_BRENT",
    "gia rau the gioi": "OIL_BRENT",
    "wti": "OIL_WTI",
    "dau wti": "OIL_WTI",
    "dau tho wti": "OIL_WTI",
    "kep ti": "OIL_WTI",
    "voi kep ti": "OIL_WTI",
    "vang the gioi": "WORLD_GOLD",
    "xau": "WORLD_GOLD",
    "bac the gioi": "WORLD_SILVER",
    "gia bac": "WORLD_SILVER",
    "xag": "WORLD_SILVER",
    "usd vnd": "USD_VND",
    "ty gia do": "USD_VND",
    "do la my": "USD_VND",
}

REQUIRED_SOURCE_GROUPS: List[str] = [
    "vtv_rss",
    "cafef_rss",
    "vn_stock_index",
    "vn_gold",
    "vn_fuel",
    "crypto",
    "global_commodity_fx",
    "search_rss",
]
