# KẾ HOẠCH TRIỂN KHAI MCP ENDPOINT WEBSEARCH TIN TỨC, THỜI SỰ, KINH TẾ, CHỨNG KHOÁN, HÀNG HÓA & CRYPTO TỔNG HỢP

**Mục tiêu:** Xây dựng mới một MCP Endpoint Server độc lập chạy trên **Port `8006`** (`mcp_market_news_hub`) phục vụ hệ sinh thái XiaoZhi Voice Assistant, đáp ứng tra cứu thời gian thực:
1. **Thị trường Việt Nam (`cafef.vn` + nguồn chuyên biệt dự phòng):** Giá vàng trong nước (SJC, nhẫn tròn), giá xăng dầu, chỉ số VN-Index / HNX-Index / UPCoM, giá hiện tại của mã chứng khoán bất kỳ, và tin tức vĩ mô mới nhất.
2. **Thị trường Quốc tế, Crypto & Tỷ giá:** Giá tiền mã hóa (**Bitcoin `BTC`, Ethereum `ETH`, Solana `SOL`**, ... theo USD & VND + % 24h), hàng hóa thế giới (**dầu thô `Brent`, `WTI`**, **giá vàng thế giới `XAU/USD`**, **bạc thế giới `XAG/USD`**), và **tỷ giá `USD/VND`**.
3. **Tin tức thời sự (`vtv.vn` & `cafef.vn`):** Thời sự, đời sống, chính trị, xã hội, thế giới, kinh tế, và tìm kiếm bài viết theo từ khóa trực tuyến.

---

## MỤC LỤC

1. [Nguyên tắc kiến trúc & Tiêu chuẩn thương mại](#1-nguyên-tắc-kiến-trúc--tiêu-chuẩn-thương-mại)
2. [Kiến trúc tổng thể & Luồng xử lý (Sơ đồ trực quan)](#2-kiến-trúc-tổng-thể--luồng-xử-lý-sơ-đồ-trực-quan)
3. [Thiết kế Bộ Tool MCP tinh gọn & Hợp đồng dữ liệu](#3-thiết-kế-bộ-tool-mcp-tinh-gọn--hợp-đồng-dữ-liệu)
4. [Lộ trình triển khai theo từng giai đoạn](#4-lộ-trình-triển-khai-theo-từng-giai-đoạn)
   - [Giai đoạn 1: Khảo sát nguồn dữ liệu thật & Chốt Contract](#giai-đoạn-1-khảo-sát-nguồn-dữ-liệu-thật--chốt-contract)
   - [Giai đoạn 2: Xây dựng Core Runtime (Server Port 8006, HTTP Pool, TTL Cache, Circuit Breaker)](#giai-đoạn-2-xây-dựng-core-runtime-server-port-8006-http-pool-ttl-cache-circuit-breaker)
   - [Giai đoạn 3: Phát triển nhóm Provider Thị trường VN, Quốc tế, Hàng hóa, Crypto & Tỷ giá](#giai-đoạn-3-phát-triển-nhóm-provider-thị-trường-vn-quốc-tế-hàng-hóa-crypto--tỷ-giá)
   - [Giai đoạn 4: Phát triển nhóm Provider Tin tức RSS (`vtv.vn`, `cafef.vn`), Search & Daily Digest](#giai-đoạn-4-phát-triển-nhóm-provider-tin-tức-rss-vtvvn-cafefvn-search--daily-digest)
   - [Giai đoạn 5: Tích hợp XiaoZhi Voice Cluster, Scripts vận hành & Nghiệm thu End-to-End](#giai-đoạn-5-tích-hợp-xiaozhi-voice-cluster-scripts-vận-hành--nghiệm-thu-end-to-end)
   - [Giai đoạn 6: Khắc phục Race Condition trộn luồng LLM/TTS & Backlog ASR khi gọi Tool](#giai-đoạn-6-khắc-phục-race-condition-trộn-luồng-llmtts--backlog-asr-khi-gọi-tool)

---

## 1. Nguyên tắc kiến trúc & Tiêu chuẩn thương mại

1. **Chia để trị (Divide and Conquer):**
   - Tách rạch ròi 3 lớp trong thư mục độc lập `xiaozhi-esp32-server/mcp_market_news_hub/`:
     - `core/`: Giao thức JSON-RPC 2.0 WebSocket, HTTP connection pool, TTL Cache, Single-Flight coalescing, Circuit Breaker và bộ chuẩn hóa văn phong giọng nói (TTS formatter).
     - `providers/`: Mỗi nguồn/nghiệp vụ là 1 module riêng (`stock_provider.py`, `gold_fuel_provider.py`, `crypto_provider.py`, `global_commodity_fx_provider.py`, `news_provider.py`, `search_provider.py`), có provider chính và provider dự phòng (fallback).
     - `tools/`: Giao diện tool MCP gọn nhẹ đăng ký qua registry chuẩn.
2. **Module hóa & Zero Breaking Changes:**
   - Server chạy độc lập hoàn toàn trên **Port `8006`** (không dùng chung port với `8004` Sunhouse RAG hay `8005` SmartHome Hub).
   - Không sửa đổi logic nội bộ của `xiaozhi-server`, `mcp_sunhouse_rag` hay `mcp_smarthome_hub`. Khi tích hợp chỉ thêm 1 URL vào `mcp_endpoint` trong [data/.config.yaml](file:///e:/ESP_Arduino_VSCode/Xiaozhi_Project/xiaozhi-esp32-main/xiaozhi-esp32-server/main/xiaozhi-server/data/.config.yaml#L681-L683) và thêm mục khởi động/dừng vào `Tools_server/`.
   - Nếu Port `8006` offline hoặc một website nguồn bị chậm, cơ chế **Multi-MCP Endpoint Isolation & Circuit Breaker** đã triển khai trên Voice Core bảo đảm `8004` và `8005` vẫn hoạt động bình thường.
3. **Tối ưu thương mại (Hiệu năng, Độ tin cậy & Trải nghiệm AI Voice):**
   - **TTL Cache phân tầng + Single-Flight:** Cache In-Memory có khóa coalescing chống dập nguồn khi nhiều worker hỏi trùng lúc:
     - Giá xăng dầu: TTL **30 phút**.
     - Tin tức RSS (`vtv.vn`, `cafef.vn`): TTL **3–5 phút**.
     - Giá vàng trong nước & Tỷ giá `USD/VND`: TTL **2–5 phút**.
     - Crypto (`BTC`, `ETH`, `SOL`, ...) & Hàng hóa thế giới (`Dầu Brent`, `WTI`, `Vàng/Bạc thế giới`): TTL **15–30 giây** (ngoài giờ giao dịch hàng hóa giữ tối đa `5 phút`).
     - VN-Index & mã cổ phiếu: **15–30 giây** trong giờ giao dịch (`09:00–15:00` T2–T6), **10 phút** ngoài giờ/cuối tuần.
   - **Hard Timeout & Circuit Breaker theo từng Provider:** Timeout mỗi request HTTP tối đa **`2.5s`** (tổng thời gian xử lý tool **≤ `3.5s`**). Nếu 1 nguồn lỗi liên tiếp `3` lần hoặc timeout -> ngắt mạch tạm `30s` và tự chuyển nguồn dự phòng.
   - **Tối ưu cho LLM & TTS Loa ESP32 (VieNeuTTS):**
     - Chỉ công bố **3 tool** ngắn gọn (tránh phình prompt cache vốn đang có ~45 tool).
     - Output loại bỏ HTML tag, bảng Markdown phức tạp và **không nhét URL dài** vào đoạn text trả về để TTS đọc mượt tự nhiên.
     - **Chống đọc đánh vần ALL-CAPS trên VieNeuTTS:** Tuyệt đối không trả tên riêng/chỉ số/tiền tệ ở dạng in hoa toàn bộ (`BITCOIN`, `SUNHOUSE`, `VIETCOMBANK`, `VN-INDEX`, `USD`, `VND`, `BRENT`) — chuẩn hóa ngay ở cả `tts_formatter.py` lẫn `agent-base-prompt.txt` về dạng tự nhiên (`Bitcoin`, `Sunhouse`, `Vietcombank`, `Vn Index`, `đô la Mỹ`, `đồng`, `Brent`).
     - Có bảng ánh xạ từ khóa phát âm STT tiếng Việt cho mã CK, hàng hóa & coin (*"Vờ Cờ Bê" -> `VCB`*, *"Hòa Phát" -> `HPG`*, *"Bít coi" -> `BTC`*, *"E thê ri um" -> `ETH`*, *"Sô la na" -> `SOL`*, *"Dầu Bờ ren" -> `Brent`*).
   - **Fail-Fast & Trung thực:** Không bao giờ bịa số liệu hay trả tin/giá cũ quá hạn mà không cảnh báo thời điểm cập nhật; khi tất cả nguồn đều lỗi, trả `success: false` kèm thông điệp rõ ràng.

---

## 2. Kiến trúc tổng thể & Luồng xử lý (Sơ đồ trực quan)

![Sơ đồ kiến trúc tổng thể MCP Hub Port 8006](./assets/mcp_websearch_architecture.svg)

<details>
<summary>Mã nguồn Mermaid gốc (dành cho trình xem hỗ trợ Mermaid)</summary>

```mermaid
flowchart TD
    ESP["1. Loa ESP32-S3\nHỏi giá vàng, xăng, chứng khoán, Bitcoin, tin VTV/CafeF"]
    CORE["2. XiaoZhi Voice Core + LLM\nChọn 1 trong 3 Tool MCP Port 8006"]
    WS["3. MCP Hub Port 8006 (aiohttp + JSON-RPC 2.0)\n/mcp_endpoint/mcp/ và /health"]

    CACHE["4. Lớp 1: Memory TTL Cache + Single-Flight\nHit cache trả ngay dưới 10ms"]
    CB["5. Lớp 2: Circuit Breaker + Async HTTP Pool\nTimeout 2.5s mỗi nguồn, cô lập từng provider"]

    P1["6a. Provider Thị trường VN\nCafeF + Fallback: Vàng SJC, Xăng, VN-Index, Mã CK"]
    P2["6b. Provider Quốc tế & Crypto\nBinance, CoinGecko, Yahoo/FX: BTC, ETH, SOL, Dầu Brent/WTI, Vàng/Bạc TG, USD/VND"]
    P3["6c. Provider Tin tức\nVTV RSS + CafeF RSS: Thời sự, Đời sống, Thế giới, Vĩ mô"]
    P4["6d. Provider Tìm kiếm\nLọc từ khóa / site:vtv.vn, cafef.vn"]

    FMT["7. TTS Voice Formatter\nChuẩn hóa số, bỏ HTML/URL dài, tóm tắt gọn cho loa"]
    OUT["8. Phản hồi JSON-RPC -> Voice Core -> Loa đọc tự nhiên"]

    ESP ==> CORE ==> WS ==> CACHE
    CACHE ==>|"Cache Hit"| FMT
    CACHE ==>|"Cache Miss"| CB

    CB --> P1
    CB --> P2
    CB --> P3
    CB --> P4

    P1 --> FMT
    P2 --> FMT
    P3 --> FMT
    P4 --> FMT

    FMT ==> OUT

    style ESP fill:#1e293b,stroke:#94a3b8,stroke-width:2px,color:#ffffff
    style CORE fill:#1e3a8a,stroke:#60a5fa,stroke-width:2px,color:#ffffff
    style WS fill:#14532d,stroke:#4ade80,stroke-width:3px,color:#ffffff
    style CACHE fill:#78350f,stroke:#fbbf24,stroke-width:2px,color:#ffffff
    style CB fill:#7f1d1d,stroke:#f87171,stroke-width:2px,color:#ffffff
    style FMT fill:#3b0764,stroke:#c084fc,stroke-width:2px,color:#ffffff
    style OUT fill:#1e293b,stroke:#94a3b8,stroke-width:2px,color:#ffffff
```

</details>

---

## 3. Thiết kế Bộ Tool MCP tinh gọn & Hợp đồng dữ liệu

Chỉ đăng ký **3 tool** trên Port `8006` để tối ưu độ chính xác Function Calling:

| STT | Tên Tool | Chức năng chính | Tham số đầu vào chính |
| :--- | :--- | :--- | :--- |
| 1 | `vn_market_lookup` | Tra cứu số liệu thị trường real-time: vàng trong nước/thế giới, bạc, xăng, dầu Brent/WTI, VN-Index, cổ phiếu bất kỳ, Crypto (BTC, ETH, SOL...) & tỷ giá USD/VND | `asset_type` (`gold` \| `world_gold` \| `silver` \| `fuel` \| `oil_brent` \| `oil_wti` \| `index` \| `stock` \| `crypto` \| `forex` \| `overview`), `symbol` (tùy chọn mã CK `FPT`/`VCB`, coin `BTC`/`ETH`/`SOL`, dầu `BRENT`/`WTI`, hoặc tiền tệ `USD`), `region_or_brand` (tùy chọn `SJC`/`DOJI`/`vùng 1`/`vùng 2`) |
| 2 | `vn_news_briefing` | Tra cứu tin tức thời sự (`vtv.vn`), kinh tế/vĩ mô (`cafef.vn`) & tìm theo từ khóa | `source` (`vtv` \| `cafef` \| `all`), `category` (`thoi_su` \| `chinh_tri` \| `xa_hoi` \| `doi_song` \| `the_gioi` \| `vi_mo` \| `chung_khoan` \| `doanh_nghiep`), `query` (từ khóa tìm kiếm), `limit` (mặc định `5`), `include_detail` (`false` mặc định; `true` khi cần tóm tắt sâu bài top) |
| 3 | `vn_daily_digest` | Điểm tin nhanh tổng hợp trong 1 lượt gọi (Tin nóng VTV + Vĩ mô CafeF + VN-Index + Vàng SJC/TG + Dầu Brent + BTC + USD/VND) | `focus` (`all` \| `news` \| `finance` \| `global`) |

---

## 4. Lộ trình triển khai theo từng giai đoạn

> **Quy tắc bắt buộc:** Thực hiện tuần tự từng giai đoạn; chỉ chuyển sang giai đoạn kế tiếp khi toàn bộ checklist của giai đoạn hiện tại đạt `[x]` và **bài test đạt tiêu chí PASS**.

---

### Giai đoạn 1: Khảo sát nguồn dữ liệu thật & Chốt Contract

**Phạm vi:** Kiểm chứng endpoint thực tế (HTTP status, tốc độ phản hồi, format JSON/XML) từ môi trường mạng server hiện tại trước khi viết logic parser.
*(Ghi chú khảo sát sơ bộ đã xác nhận: Binance `BTCUSDT`/`ETHUSDT`/`SOLUSDT`, CoinGecko `bitcoin,ethereum,solana` (`usd,vnd`), Yahoo Finance chart API `BZ=F` (Brent), `CL=F` (WTI), `GC=F` (Vàng thế giới), `SI=F` (Bạc thế giới), `USDVND=X` (Tỷ giá USD/VND), `vtv.vn/rss/{home,the-gioi,kinh-te,doi-song,chinh-tri}.rss` đều trả `200`; riêng `vtv.vn/rss/thoi-su.rss` trả `404`, `cafef.vn/rss.chn` và `portal.vietcombank.com.vn` từng timeout — cần chốt danh sách endpoint ổn định + fallback ở giai đoạn này.)*

**Checklist hạng mục:**
- [x] **1.1** Kiểm chứng toàn bộ danh mục RSS thật của `vtv.vn` (`home.rss`, `chinh-tri.rss`, `xa-hoi.rss`, `doi-song.rss`, `the-gioi.rss`, `kinh-te.rss`, ...) và `cafef.vn` (`home.rss`, `thi-truong-chung-khoan.rss`, `tai-chinh-ngan-hang.rss`, `tai-chinh-quoc-te.rss`, `vi-mo-dau-tu.rss`, `bat-dong-san.rss`, `doanh-nghiep.rss`, `thi-truong.rss`, `xa-hoi.rss`, `song.rss`).
- [x] **1.2** Kiểm chứng endpoint JSON công khai cho **Chứng khoán & VN-Index** (VNDirect `api-finfo.vndirect.com.vn/v4/{stock_prices,vnmarket_prices}` + fallback `cafef.vn/du-lieu/Ajax/PageNew/DataHistory/PriceHistory.ashx` & `vps.com.vn`).
- [x] **1.3** Kiểm chứng endpoint/trang dữ liệu cho **Giá vàng trong nước** (PNJ JSON `edge-api.pnj.io` + CafeF SSR `cafef.vn/du-lieu/gia-vang-hom-nay/trong-nuoc.chn` + Webgia SJC fallback) và **Giá xăng dầu** (`webgia.com/gia-xang-dau/petrolimex/` + `24h.com.vn` fallback).
- [x] **1.4** Chốt endpoint **Crypto, Hàng hóa Thế giới & Tỷ giá `USD/VND`**:
  - **Crypto (`BTC`, `ETH`, `SOL`, ...):** Binance batch ticker + CoinGecko (`usd,vnd,include_24hr_change=true`).
  - **Dầu & Kim loại thế giới (`Brent` `BZ=F`, `WTI` `CL=F`, `Vàng TG` `GC=F`, `Bạc TG` `SI=F`):** Yahoo Finance chart v8 JSON + nguồn dự phòng `webgia.com`.
  - **Tỷ giá `USD/VND`:** `USDVND=X` + nguồn tỷ giá ngân hàng (`webgia.com/ty-gia/vietcombank/`) dự phòng.
- [x] **1.5** Chốt cơ chế **Web Search fallback theo từ khóa** khi người dùng hỏi tin cũ/chủ đề hẹp trên `vtv.vn` & `cafef.vn` (RSS search + Google News RSS `site:vtv.vn` / `site:cafef.vn`).
- [x] **1.6** Khởi tạo cấu trúc thư mục `xiaozhi-esp32-server/mcp_market_news_hub/` và tài liệu mapping schema nội bộ (`config/sources.py`).

**Bài test & Tiêu chí PASS Giai đoạn 1:**
- **Bài test:** Chạy script probe kiểm tra đồng loạt tất cả URL đã chốt cho 7 nhóm dữ liệu (VTV RSS, CafeF RSS, Chứng khoán/VN-Index, Vàng/Xăng VN, Crypto BTC/ETH/SOL, Hàng hóa thế giới Brent/WTI/Vàng/Bạc, Tỷ giá USD/VND).
- **Tiêu chí PASS:**
  1. 100% nhóm dữ liệu có **ít nhất 1 nguồn chính (HTTP 200) và 1 phương án dự phòng/xử lý lỗi**.
  2. Độ trễ mỗi endpoint khi mạng bình thường **< `2.0s`**, parse ra đủ trường số liệu & ngày/giờ cập nhật hợp lệ.

---

### Giai đoạn 2: Xây dựng Core Runtime (Server Port 8006, HTTP Pool, TTL Cache, Circuit Breaker)

**Phạm vi file mới dự kiến:**
- `xiaozhi-esp32-server/mcp_market_news_hub/main.py`
- `xiaozhi-esp32-server/mcp_market_news_hub/core/http_client.py`
- `xiaozhi-esp32-server/mcp_market_news_hub/core/cache.py`
- `xiaozhi-esp32-server/mcp_market_news_hub/core/circuit_breaker.py`
- `xiaozhi-esp32-server/mcp_market_news_hub/core/tts_formatter.py`
- `xiaozhi-esp32-server/mcp_market_news_hub/tools/__init__.py`
- `xiaozhi-esp32-server/mcp_market_news_hub/tests/test_core_runtime.py`

**Checklist hạng mục:**
- [x] **2.1** Xây dựng `core/cache.py`: `TTLCache` bất đồng bộ kèm **Single-Flight lock theo key** (nhiều request trùng key lúc cache miss chỉ gọi mạng 1 lần), hỗ trợ TTL động (giờ giao dịch vs ngoài giờ).
- [x] **2.2** Xây dựng `core/circuit_breaker.py`: theo dõi trạng thái từng nguồn (`CLOSED` -> `OPEN` sau N lỗi liên tiếp -> cooldown `30s` -> `HALF_OPEN`), đảm bảo 1 website chậm/chết không làm nghẽn các nguồn khác.
- [x] **2.3** Xây dựng `core/http_client.py`: dùng `httpx.AsyncClient` connection pool dùng chung, header giả lập trình duyệt chuẩn, `timeout=2.5s` (connect `1.2s`, read `2.5s`), có retry an toàn 1 lần cho lỗi kết nối tạm thời.
- [x] **2.4** Xây dựng `core/tts_formatter.py`: chuẩn hóa đơn vị tiền/điểm dễ nghe trên loa (`triệu đồng/lượng`, `đồng/lít`, `điểm`, `đô la Mỹ`), cắt thẻ HTML, loại bỏ URL dài khỏi text TTS, và **tự động khử chữ in hoa toàn bộ ALL-CAPS** (chuyển `BITCOIN` -> `Bitcoin`, `VN-INDEX`/`VNINDEX` -> `Vn Index`, `USD` -> `đô la Mỹ`, `VND` -> `đồng`, `BRENT` -> `Brent`, tiêu đề RSS in hoa -> chữ thường/viết hoa đầu câu) để VieNeuTTS đọc tự nhiên không đánh vần.
- [x] **2.5** Xây dựng `main.py` chạy `aiohttp` trên **Port `8006`**: hỗ trợ đầy đủ JSON-RPC 2.0 (`initialize`, `notifications/initialized`, `tools/list`, `tools/call`, `ping`), xử lý route `/mcp_endpoint/mcp/`, `/mcp_endpoint/call/` và HTTP `/health` (kèm thống kê cache hit/circuit breaker).

**Bài test & Tiêu chí PASS Giai đoạn 2:**
- **Bài test (`pytest test_core_runtime.py`):**
  1. Test Single-Flight + TTL Cache: bắn 10 coroutine song song cùng key -> hàm fetch gốc chỉ chạy **1 lần**, 9 coroutine còn lại nhận kết quả chia sẻ.
  2. Test Circuit Breaker: giả lập nguồn `cafef` lỗi 3 lần liên tiếp -> lần thứ 4 bỏ qua tức thì (`< 5ms`) không chờ timeout, sau thời gian cooldown thử lại bình thường.
  3. Test WebSocket JSON-RPC handshake tới app Port `8006`: `initialize` -> `tools/list` -> `/health` HTTP 200.
- **Tiêu chí PASS:** 100% unit test core PASS; server khởi động dưới `1s`, `/health` trả `status: "ok"`.

---

### Giai đoạn 3: Phát triển nhóm Provider Thị trường VN, Quốc tế, Hàng hóa, Crypto & Tỷ giá

**Phạm vi file mới dự kiến:**
- `xiaozhi-esp32-server/mcp_market_news_hub/providers/stock_provider.py`
- `xiaozhi-esp32-server/mcp_market_news_hub/providers/gold_fuel_provider.py`
- `xiaozhi-esp32-server/mcp_market_news_hub/providers/crypto_provider.py`
- `xiaozhi-esp32-server/mcp_market_news_hub/providers/global_commodity_fx_provider.py`
- `xiaozhi-esp32-server/mcp_market_news_hub/tools/market_tool.py` (`vn_market_lookup`)
- `xiaozhi-esp32-server/mcp_market_news_hub/tests/test_market_providers.py`

**Checklist hạng mục:**
- [x] **3.1** Triển khai `crypto_provider.py` (**Bitcoin `BTC`, Ethereum `ETH`, Solana `SOL` & các mã Crypto**):
  - Lấy giá `USD`, biến động `% 24h`, giá cao/thấp 24h từ Binance batch API + giá `VND` từ CoinGecko (hoặc quy đổi qua `USD/VND` nếu CoinGecko rate-limit); TTL `20s`.
- [x] **3.2** Triển khai `global_commodity_fx_provider.py` (**Hàng hóa Thế giới & Tỷ giá `USD/VND`**):
  - **Dầu thô thế giới:** `Brent` (`BZ=F`), `WTI` (`CL=F`) kèm biến động `%` trong ngày; TTL `20–30s`.
  - **Kim loại quý thế giới:** `Vàng thế giới` (`GC=F` / `XAU/USD`), `Bạc thế giới` (`SI=F` / `XAG/USD`) đơn vị USD/ounce; TTL `20–30s`.
  - **Tỷ giá ngoại tệ:** `USD/VND` (`USDVND=X` + fallback tỷ giá ngân hàng); TTL `3 phút`.
- [x] **3.3** Triển khai `stock_provider.py` (**VN-Index & Mã chứng khoán bất kỳ**):
  - Tra cứu chỉ số `VN-Index`, `HNX-Index`, `UPCoM-Index` (điểm, +/- điểm, +/- %, thanh khoản).
  - Tra cứu mã cổ phiếu bất kỳ (HOSE/HNX/UPCoM): giá hiện tại, tham chiếu, trần, sàn, +/- %, khối lượng.
  - Tích hợp từ điển/fuzzy matching tên doanh nghiệp & phiên âm STT tiếng Việt (*"Hòa Phát" -> `HPG`*, *"Vietcombank" / "Vờ Cờ Bê" -> `VCB`*, *"Vinamilk" -> `VNM`*, ...).
- [x] **3.4** Triển khai `gold_fuel_provider.py` (**Giá vàng trong nước & Giá xăng dầu VN**):
  - Giá vàng: SJC miếng, nhẫn tròn trơn 9999, DOJI/PNJ (mua vào, bán ra, chênh lệch, ngày cập nhật); TTL `3 phút`.
  - Giá xăng dầu: **Xăng E10 RON 95 (mức 3 & mức 5)**, Xăng E5 RON 92, Dầu Diesel (giá vùng 1/vùng 2, hỗ trợ lọc theo loại xăng E10/E5/diesel và kỳ điều chỉnh mới nhất); TTL `30 phút`.
- [x] **3.5** Hoàn thiện tool `vn_market_lookup` (`tools/market_tool.py`): định tuyến theo `asset_type` & STT alias, xử lý trường hợp mã chứng khoán/coin không tồn tại (báo rõ ràng, không đoán mò), và hỗ trợ chế độ `overview` trả nhanh bộ chỉ số chính (`VN-Index`, Vàng SJC & Thế giới, **Xăng E10 RON 95** & Dầu Brent, `BTC`, `USD/VND`).

**Bài test & Tiêu chí PASS Giai đoạn 3:**
- **Bài test (`pytest test_market_providers.py` + live check):**
  1. Unit test mock JSON cho đầy đủ các nhóm (`gold`, `world_gold`, `silver`, `fuel`, `oil_brent`, `oil_wti`, `index`, `stock`, `crypto` BTC/ETH/SOL, `forex` USD/VND), test STT fuzzy alias (`"Hòa Phát"`, `"Vờ Cờ Bê"`, `"Bít coi"`, `"Dầu Bờ ren"`), test mã rác (`"XYZ999"`) trả lỗi sạch.
  2. Live integration test (1 lần/loại): gọi `vn_market_lookup` tới mạng thật cho `VN-Index`, `FPT`/`HPG`, `gold`, `world_gold`, `silver`, `fuel`, `oil_brent`, `oil_wti`, `BTC`, `ETH`, `SOL`, `USD/VND`.
- **Tiêu chí PASS:**
  1. 100% unit test PASS.
  2. Live test trả về số liệu thật hợp lệ kèm mốc thời gian, không chứa tag HTML/URL thô, thời gian thực thi mỗi lệnh `< 2.5s` (cache miss) và `< 15ms` (cache hit).

---

### Giai đoạn 4: Phát triển nhóm Provider Tin tức RSS (`vtv.vn`, `cafef.vn`), Search & Daily Digest

**Phạm vi file mới dự kiến:**
- `xiaozhi-esp32-server/mcp_market_news_hub/providers/news_provider.py`
- `xiaozhi-esp32-server/mcp_market_news_hub/providers/search_provider.py`
- `xiaozhi-esp32-server/mcp_market_news_hub/tools/news_tool.py` (`vn_news_briefing`, `vn_daily_digest`)
- `xiaozhi-esp32-server/mcp_market_news_hub/tests/test_news_providers.py`

**Checklist hạng mục:**
- [x] **4.1** Triển khai `news_provider.py`:
  - Map chuẩn các chuyên mục `vtv.vn` (`thoi_su`/`home`, `chinh_tri`, `xa_hoi`, `doi_song`, `the_gioi`, `kinh_te`) và `cafef.vn` (`vi_mo`, `chung_khoan`, `tai_chinh`, `doanh_nghiep`, `bat_dong_san`).
  - Parse RSS 2.0 XML chuẩn hóa: trích `title`, mô tả sạch HTML, `published_at` (giờ VN), sắp xếp mới nhất trước, lọc bỏ bài quá cũ hoặc trùng tiêu đề.
  - Hỗ trợ `include_detail=True`: fetch bài chi tiết tối đa 1–2 bài top và trích lọc 3–5 câu nội dung chính để LLM tóm tắt chính xác.
- [x] **4.2** Triển khai `search_provider.py`:
  - Khi user truyền `query` (ví dụ *"giá điện mới nhất"*, *"bão"*, *"lãi suất Fed"*): trước tiên lọc khớp thông minh trên tập RSS đa chuyên mục đã cache; nếu không có bài khớp, kích hoạt **tìm kiếm trực tuyến dự phòng** (`Google News RSS` giới hạn `site:vtv.vn` / `site:cafef.vn` hoặc nguồn tìm kiếm web tương đương) trong giới hạn `2.5s`.
- [x] **4.3** Triển khai tool `vn_news_briefing` và `vn_daily_digest`:
  - `vn_daily_digest` gọi song song (`asyncio.gather`) top tin VTV + CafeF + `overview` thị trường (VN-Index, Vàng SJC/Thế giới, Xăng/Dầu Brent, `BTC`, `USD/VND`) trong tổng thời gian `< 3s`.

**Bài test & Tiêu chí PASS Giai đoạn 4:**
- **Bài test (`pytest test_news_providers.py` + live check):**
  1. Unit test parse RSS XML mẫu (bao gồm CDATA, HTML entities, thiếu pubDate) và kiểm tra deduplicate + loại bỏ URL dài khỏi TTS text.
  2. Live test gọi `vn_news_briefing` cho VTV (`the_gioi`, `doi_song`, `home`), CafeF (`vi_mo`), tìm theo `query`, và gọi `vn_daily_digest`.
- **Tiêu chí PASS:**
  1. 100% unit test PASS.
  2. Live test trả về `3–5` tin mới nhất trong ngày/gần nhất, text sạch dấu tiếng Việt, `vn_daily_digest` hoàn tất tổng hợp `< 3.0s`.

---

### Giai đoạn 5: Tích hợp XiaoZhi Voice Cluster, Scripts vận hành & Nghiệm thu End-to-End

**Phạm vi thay đổi tích hợp (tối thiểu, an toàn):**
- `xiaozhi-esp32-server/main/xiaozhi-server/data/.config.yaml` (thêm dòng `ws://127.0.0.1:8006/mcp_endpoint/mcp/?token=market_news_secret_token`)
- `xiaozhi-esp32-server/Tools_server/5_KHOI_DONG_MARKET_NEWS_MCP_SERVER.bat` *(mới)*
- `xiaozhi-esp32-server/Tools_server/DUNG_MARKET_NEWS_MCP_SERVER.bat` *(mới)*
- Cập nhật `KHOI_DONG_TAT_CA_SERVER.bat`, `DUNG_TAT_CA_SERVER.bat`, `CAU_HINH_FIREWALL_TAT_CA_CONG.bat`
- File kiểm thử tích hợp end-to-end trong `mcp_market_news_hub/tests/test_e2e_websocket_tools.py`

**Checklist hạng mục:**
- [x] **5.1** Tạo script `Tools_server/5_KHOI_DONG_MARKET_NEWS_MCP_SERVER.bat` & `DUNG_MARKET_NEWS_MCP_SERVER.bat`; cập nhật script khởi động/dừng tất cả server và mở port `8006` trong `CAU_HINH_FIREWALL_TAT_CA_CONG.bat`.
- [x] **5.2** Thêm URL Port `8006` vào danh sách `mcp_endpoint` của `data/.config.yaml`.
- [x] **5.3** Chạy kiểm thử tích hợp giữa `UnifiedToolHandler` của `xiaozhi-server` với cả 3 MCP endpoint `[8004, 8005, 8006]` (cả khi các cổng bật và khi có cổng chết + `device_mcp` refresh giữa chừng + smoke test thật Port `8006`) -> không rơi tool của nhau và độ trễ khởi tạo vẫn nhanh.
- [ ] **5.4** Restart cụm Voice Cluster + khởi động Port `8006`, test giọng nói trực tiếp trên **loa ESP32-S3 thật** qua đầy đủ các câu lệnh:
  - *"Giá vàng SJC, vàng thế giới và bạc thế giới hôm nay bao nhiêu?"*
  - *"Giá xăng E10 RON 95, dầu Brent và WTI hôm nay thế nào?"*
  - *"VN-Index hôm nay tăng hay giảm? Giá cổ phiếu FPT / Hòa Phát hiện tại bao nhiêu?"*
  - *"Giá Bitcoin, Ethereum và Solana hiện tại bao nhiêu đô? Tỷ giá USD/VND hôm nay bao nhiêu?"*
  - *"Tin tức vĩ mô mới nhất trên CafeF và thời sự thế giới hôm nay trên VTV có gì?"*
  - *"Điểm tin sáng nay cho mình nghe đi."*
- [x] **5.5** Kiểm tra `server.log` và log Port `8006`: xác nhận `[CACHE_HIT_TRACKER]` nạp đủ `48` tools (`45` cũ + `3` tools mới), TTS đọc trôi chảy tự nhiên và SmartHome `8005` / Sunhouse `8004` vẫn hoạt động bình thường (`server.log` đến `15:46` xác nhận `ToolsCnt=48`, `0 ERROR`, cả `8004`/`8005`/`8006` ổn định).

**Bài test & Tiêu chí PASS Giai đoạn 5 (Nghiệm thu cuối):**
- **Tiêu chí PASS:**
  1. Toàn bộ suite unit test (`test_core_runtime.py`, `test_market_providers.py`, `test_news_providers.py`, `test_e2e_websocket_tools.py`) + suite hồi quy `test_mcp_endpoint_isolation.py` PASS 100%.
  2. Trên loa ESP32 thật: toàn bộ nhóm truy vấn (Vàng/Xăng VN, Dầu Brent/WTI, Vàng/Bạc TG, VN-Index/Cổ phiếu bất kỳ, Crypto BTC/ETH/SOL, Tỷ giá USD/VND, Tin VTV/CafeF, Điểm tin tổng hợp) trả lời đúng dữ liệu thực tế hiện tại, giọng đọc rõ ràng không vướng link/HTML, và tắt nóng Port `8006` không làm gián đoạn `8004`/`8005`.

---

### Giai đoạn 6: Khắc phục Race Condition trộn luồng LLM/TTS & Backlog ASR khi gọi Tool

**Mô tả sự cố thực tế đã phân tích (Test `01/12/2026` — session `2ea24e90-f6b2-42be-8b7f-41ccbafd6510`, device `68:ee:8f:4d:87:1c`):**
- **Hiện tượng trên loa ESP32 & `server.log`:**
  - Người dùng hỏi câu 1 (`"giá vàng SGC hiện tại đang là bao nhiêu"`, `11:49:43`), loa ESP32 đã chuyển `listening -> speaking` (`Thinking`) và tắt mic (`I (178800) AudioService: Disabling voice processing`).
  - Nhưng đúng `20ms` sau khi nhận hiển thị tool `% vn_market_lookup` (`I (180930)`), loa bất ngờ nhảy `speaking -> listening` (`I (180950)`) rồi phát lại nội dung bị **trộn chữ từng mảnh** như `"Mình nghĩ bạn đang nói vàng SJC đ Vàngúng không, v SJC đì Sang ở mức GC..."` (trông giống LLM sai chính tả).
- **4 nguyên nhân gốc đã xác minh từ log & mã nguồn:**
  1. **Backlog ASR queue trong lúc chờ Groq (`core/providers/asr/base.py`):** `asr_text_priority_thread` xử lý tuần tự bằng `future.result()`. Khi Groq ASR Turn 1 phản hồi chậm `6.704s` (`11:49:37 -> 11:49:43`), ESP32 chưa nhận `tts:start` nên tiếp tục gửi audio lên làm `asr_audio_queue` ùn `92` gói (`~5.5s`). Khi Turn 1 gửi `tts:start`, server không xả phần backlog cũ này nên `11:49:44–11:49:46` thread ASR vẫn lôi audio tồn ra nhận diện câu `"Đó là đúng rồi"`, gọi `startToChat` lần 2 -> tưởng nhầm barge-in nên `handleAbortMessage()` bắn `{"type": "tts", "state": "stop"}` về ESP32 làm máy tự bật lại `listening`.
  2. **Reset `conn.client_abort` quá sớm (`core/handle/receiveAudioHandle.py`):** `startToChat()` gọi `handleAbortMessage()` đặt `conn.client_abort = True`, nhưng ngay sau đó đặt lại `conn.client_abort = False` và đẩy Turn 2 vào `ThreadPoolExecutor` trong khi Turn 1 vẫn đang block ở `future.result(timeout=tool_call_timeout)` chờ tool MCP (`core/connection.py`).
  3. **Lỗi đệ quy cướp `sentence_id` ở `depth > 0` (`core/connection.py`):** Khi Turn 1 xong `vn_market_lookup` và đệ quy sang `depth = 1`, nhánh `else` đọc lại thuộc tính dùng chung `current_sentence_id = self.sentence_id` — vốn đã bị Turn 2 ghi đè thành `ID_2`. Turn 1 vô hiệu hóa hoàn toàn bộ lọc `sentence_id` trong TTS thread (`core/providers/tts/base.py`).
  4. **Trộn chung `tts_text_buff` và làm hỏng `dialogue`:** Vì cả 2 luồng `conn.chat()` cùng dùng chung `ID_2`, hai phản hồi hoàn chỉnh của DeepSeek (`assistant(len=364)` và `assistant(len=351)`) bị đẩy token đan xen vào chung `self.tts_text_buff` trước khi cắt câu sang `VieNeuTTSProvider`, đồng thời ghi chéo vào `self.dialogue` (`[user, user, assistant(tc), tool, assistant(tc), tool, assistant, assistant]`).

**Phạm vi thay đổi dự kiến (Zero Breaking Changes đối với ESP32 firmware & MCP Hubs):**
- `xiaozhi-esp32-server/main/xiaozhi-server/core/providers/asr/base.py`
- `xiaozhi-esp32-server/main/xiaozhi-server/core/handle/receiveAudioHandle.py`
- `xiaozhi-esp32-server/main/xiaozhi-server/core/handle/sendAudioHandle.py`
- `xiaozhi-esp32-server/main/xiaozhi-server/core/handle/abortHandle.py`
- `xiaozhi-esp32-server/main/xiaozhi-server/core/connection.py`
- `xiaozhi-esp32-server/main/xiaozhi-server/core/providers/tts/base.py`
- `xiaozhi-esp32-server/main/xiaozhi-server/tests/test_turn_race_condition.py` *(mới)*

**Checklist hạng mục:**
- [x] **6.1** Xử lý tận gốc backlog ASR queue (`core/providers/asr/base.py`, `core/handle/sendAudioHandle.py`, `core/handle/receiveAudioHandle.py` & `core/connection.py`):
  - Bổ sung `ConnectionHandler.drain_asr_audio_queue()` & helper `drain_half_duplex_asr_backlog()`: khi server gửi `stt` + `tts:start` (`conn.client_is_speaking = True`) trong chế độ nửa song công (`not conn.client_aec` và `client_listen_mode != "realtime"`), tắt `conn.client_is_listening`, xả sạch các gói audio cũ đang tồn trong `conn.asr_audio_queue` và gọi `conn.reset_audio_states()`.
  - Trong `handleAudioMessage()` và sau `handle_voice_stop()`, bỏ qua gói trễ / xả queue còn sót nếu đang trong `speaking` nửa song công để không dựng lượt hỏi thứ 2 giả.
- [x] **6.2** Khóa vòng đời lượt hội thoại bằng **Turn Generation Token & `cancel_event` bất biến** (`core/connection.py`, `core/handle/receiveAudioHandle.py`, `core/handle/abortHandle.py`):
  - Thêm cặp `begin_new_turn()` / `cancel_active_turn()` / `is_turn_cancelled()` cùng `_turn_lock` & `_dialogue_lock` (`threading.RLock()`). Khi `handleAbortMessage()` hoặc `startToChat()` mở lượt mới, kích hoạt `cancel_event.set()` cho Turn cũ và vô hiệu `sentence_id` nguyên tử.
  - Truyền bất biến `sentence_id` và `cancel_event` qua tham số xuống `_handle_function_result(...)` -> `chat(None, depth=depth + 1, sentence_id=..., cancel_event=...)` thay vì đọc lại `self.sentence_id` ở nhánh `depth > 0`.
  - Kiểm tra `is_turn_cancelled()` tại mọi điểm ranh giới (stream loop LLM, trước/sau `future.result()` chờ tool MCP, trước `_append_dialogue()` và `_emit_tts_dto()`).
- [x] **6.3** Cô lập trạng thái `tts_text_buff` theo `sentence_id` (`core/providers/tts/base.py`):
  - Trong `tts_text_priority_thread`, bắt buộc kiểm tra đồng thời `message.sentence_id == self.conn.sentence_id` và `message.sentence_id == self.current_sentence_id` đối với `TEXT`, `FILE`, `LAST`; bỏ qua chunk mồ côi khi chưa có `SentenceType.FIRST` hợp lệ, reset sạch `self.tts_text_buff`, `self.processed_chars`, `self._pending_prefix`, `self.is_first_sentence` khi mở `FIRST` mới, và lọc `sentence_id` cũ trong `_audio_play_priority_thread`.
- [x] **6.4** Viết bộ unit test `tests/test_turn_race_condition.py` (6 tests) mô phỏng tái hiện đúng sự cố Turn 1 chờ tool MCP bị Turn 2 chen + backlog `asr_audio_queue` + cô lập `tts_text_buff` và chạy PASS `26/26` cùng 4 suite hồi quy (`test_mcp_endpoint_isolation.py`, `test_depth_tools_invariance.py`, `test_sentence_segmentation.py`, `test_vad_guard.py`).
- [x] **6.5** Restart cụm Voice Cluster & xác minh thực tế trên log `server.log` + **loa ESP32-S3 thật** khi hỏi câu gọi tool (`vn_market_lookup`) và thử barge-in chủ động (`server.log` `14:06–15:46`: `[ASR BACKLOG DRAIN]` xả tới 34–37 gói tồn ở các lượt ASR chậm, 0 ERROR, 0 trộn chữ, Brent `92,14` + WTI `84,01` + Vàng TG quy đổi `115,63` triệu chênh `19,67` triệu chuẩn xác).

**Bài test & Tiêu chí PASS Giai đoạn 6:**
- **Bài test (`pytest tests/test_turn_race_condition.py` + `tests/test_mcp_endpoint_isolation.py` + test ESP32 thật):**
  1. Unit test chứng minh: khi Turn 1 đang kẹt chờ tool MCP (`depth=0 -> depth=1`) mà Turn 2 chen vào, Turn 1 dừng ngay sau `future.result()`, không cướp `sentence_id` của Turn 2, không ghi thêm `assistant`/`tool` rác vào `self.dialogue`, và `tts_text_queue` / `tts_text_buff` chỉ chứa duy nhất nội dung sạch của Turn 2.
  2. Unit test chứng minh: khi `asr_audio_queue` có sẵn backlog `> 50` gói trong lúc ASR câu 1 trả về và chuyển sang `send_stt_message` (`client_is_speaking=True`), backlog cũ bị loại bỏ sạch và không kích hoạt `startToChat` / `handleAbortMessage` giả.
  3. Smoke test trên loa ESP32 thật: hỏi lại chuỗi `"giá vàng SJC hiện tại đang là bao nhiêu"` + thử nói chen/cắt lời giữa lúc `% vn_market_lookup` đang chạy -> văn bản hiển thị & giọng đọc VieNeuTTS sạch 100%, không trộn chữ, không rớt `speaking -> listening` bất thường.
- **Tiêu chí PASS:**
  1. 100% unit test mới và toàn bộ suite hồi quy hiện có (`tests/`) PASS, không phát sinh hồi quy cho barge-in chủ động (`client_aec=True`).
  2. Log `server.log` không còn hiện tượng `[user, user, tool, tool, assistant, assistant]` lồng ghép cùng lúc hay câu trả lời bị đan xen ký tự giữa hai lượt chat.
