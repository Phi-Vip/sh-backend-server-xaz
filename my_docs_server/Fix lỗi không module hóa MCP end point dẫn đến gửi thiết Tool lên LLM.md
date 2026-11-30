# Fix lỗi không module hóa MCP end point dẫn đến gửi thiếu Tool lên LLM

## Mục Lục
1. [Mô tả vắn tắt lỗi đang gặp phải](#1-mô-tả-vắn-tắt-lỗi-đang-gặp-phải)
2. [Sơ đồ luồng logic hoạt động hiện tại (Chỉ ra điểm gãy)](#2-sơ-đồ-luồng-logic-hoạt-động-hiện-tại-chỉ-ra-điểm-gãy)
3. [Các nguyên tắc thiết kế bắt buộc (Chuẩn thương mại)](#3-các-nguyên-tắc-thiết-kế-bắt-buộc-chuẩn-thương-mại)
4. [Kiến trúc mục tiêu chuẩn Module hóa & Độc lập](#4-kiến-trúc-mục-tiêu-chuẩn-module-hóa--độc-lập)
5. [Kế hoạch triển khai theo từng giai đoạn có kiểm chứng](#5-kế-hoạch-triển-khai-theo-từng-giai-đoạn-có-kiểm-chứng)
   - [Giai đoạn 1: Cô lập vòng đời từng MCP Endpoint & Circuit Breaker (`mcp_endpoint_client.py` & `mcp_endpoint_handler.py`)](#giai-đoạn-1-cô-lập-vòng-đời-từng-mcp-endpoint--circuit-breaker)
   - [Giai đoạn 2: Đồng bộ làm mới Cache công cụ & Điều phối chờ khởi tạo (`unified_tool_handler.py` & `connection.py`)](#giai-đoạn-2-đồng-bộ-làm-mới-cache-công-cụ--điều-phối-chờ-khởi-tạo)
   - [Giai đoạn 3: Gia cố an toàn phòng thủ & Chống rò rỉ phía SmartHome MCP Hub (`mcp_smarthome_hub`)](#giai-đoạn-3-gia-cố-an-toàn-phòng-thủ--chống-rò-rỉ-phía-smarthome-mcp-hub)
   - [Giai đoạn 4: Kiểm thử tích hợp End-to-End (Automated Tests + Live Port 8005 + Thực tế loa ESP32)](#giai-đoạn-4-kiểm-thử-tích-hợp-end-to-end)

---

## 1. Mô tả vắn tắt lỗi đang gặp phải

- **Hiện tượng:** Khi gọi đánh thức `"Alexa"`, console của **SmartHome MCP Hub (Port 8005)** vẫn báo đã gửi đủ 2 công cụ (`smarthome_control`, `tuya_sync_devices`), nhưng khi hỏi về bóng đèn Tuya, **LLM (DeepSeek)** trả lời chỉ thấy công cụ đồng bộ Sunhouse, không thấy công cụ Tuya/SmartHome. Lỗi xảy ra **thường xuyên khi Port 8004 tắt** và **thi thoảng khi cả 8004 + 8005 cùng bật**.
- **Bản chất luồng giao tiếp:** Port **8005** không gửi tool trực tiếp lên LLM. Port **8005** gửi 2 tool về cho **Xiaozhi Voice Core (`xiaozhi-server`)**, sau đó `xiaozhi-server` mới tổng hợp tất cả tool (Plugin Server + Tool từ ESP32 `device_mcp` + các MCP Hub `8004`, `8005`) gửi lên LLM.
- **Nguyên nhân gốc (tại `xiaozhi-server`):**
  1. **Mất cô lập giữa các MCP Server:** `connect_mcp_endpoint()` dùng `asyncio.gather()` chờ **tất cả** MCP Server (`8004` + `8005`) xong hết mới gán `conn.mcp_endpoint_client`. Khi `8004` tắt/lỗi (`[WinError 1225]` mất ~2 giây), `8005` dù đã kết nối và gửi xong 2 tool trong ~10ms vẫn bị giữ ngoài `conn.mcp_endpoint_client`.
  2. **Đóng băng Cache cũ (`ToolManager._cached_tools`):** Trong ~2 giây `8004` đang kẹt, cả `8005` và ESP32 (`device_mcp`) lần lượt kích hoạt `refresh_tools()` + `current_support_functions()` trong khi `conn.mcp_endpoint_client` vẫn là `None`. Cache của `ToolManager` bị chốt với **39 tool** (thiếu 2 tool của 8005). Khi `8004` fail xong và `conn.mcp_endpoint_client` mới được gán ở `unified_tool_handler.py`, code **không gọi `tool_manager.refresh_tools()` lại**, khiến toàn bộ phiên chỉ gửi `ToolsCnt=40` (`39` + `direct_answer`) lên LLM.
  3. **Race Condition ngay cả khi cả 8004 và 8005 cùng bật:** `_connect_single_mcp_endpoint()` trả về trước khi nhận xong phản hồi `tools/list`, và `MultiMCPEndpointClient.ready` dùng `any(...)` nên báo sẵn sàng ngay khi **endpoint đầu tiên** trả lời, có thể bỏ rơi endpoint còn lại nếu đến chậm hơn vài chục ms hoặc trước khi `device_mcp` kịp refresh.

---

## 2. Sơ đồ luồng logic hoạt động hiện tại (Chỉ ra điểm gãy)

### 2.1. Luồng lỗi chính (Khi Port 8004 tắt/lỗi kéo theo Port 8005 bị mất tool)

```mermaid
flowchart TD
    S1["1. ESP32 gọi Alexa\nMở kết nối mới tới Voice Core"]
    S2["2. Voice Core khởi tạo MCP\nconn.mcp_endpoint_client = None"]
    S3["3. asyncio.gather chờ CẢ 2 cổng\n8004 (OFF) + 8005 (ON)"]

    P8005["4a. Port 8005 (t = 10ms)\nGửi đủ 2 tools cho Voice Core"]
    CACHE1["5a. 8005 gọi refresh_tools()\nNhưng mcp_endpoint_client VẪN LÀ None\n-> Cache chốt tạm 3 tools"]

    ESP_TOOLS["4b. ESP32 (t = 100ms)\nGửi 36 device_mcp tools"]
    CACHE2["5b. device_mcp gọi refresh_tools()\nNhưng mcp_endpoint_client VẪN LÀ None\n-> Cache bị CHỐT CỨNG 39 tools"]

    P8004["6. Port 8004 (t = 2000ms)\nBáo lỗi WinError 1225 Refused"]
    ASSIGN["7. gather() xong -> mới gán\nconn.mcp_endpoint_client = multi_client"]
    BUG["8. ĐIỂM GÃY (unified_tool_handler.py)\nKHÔNG gọi tool_manager.refresh_tools()"]
    LLM["9. chat() đọc cache cũ 39 tools\nGửi LLM ToolsCnt=40 -> MẤT 2 TOOL 8005"]

    S1 ==> S2 ==> S3
    S3 ==> P8005 ==> CACHE1 ==> CACHE2
    S3 --> ESP_TOOLS ==> CACHE2
    S3 ==> P8004 ==> ASSIGN ==> BUG ==> LLM
    CACHE2 -.->|"Cache cũ bị giữ nguyên"| BUG

    style P8005 fill:#14532d,stroke:#4ade80,stroke-width:3px,color:#ffffff
    style P8004 fill:#7f1d1d,stroke:#f87171,stroke-width:3px,color:#ffffff
    style CACHE2 fill:#78350f,stroke:#fbbf24,stroke-width:3px,color:#ffffff
    style BUG fill:#991b1b,stroke:#ef4444,stroke-width:4px,color:#ffffff
    style LLM fill:#7f1d1d,stroke:#f87171,stroke-width:3px,color:#ffffff
```

### 2.2. Luồng Race Condition (Vì sao "thi thoảng" bị ngay cả khi cả 8004 & 8005 đều bật)

```mermaid
flowchart TD
    A["connect_mcp_endpoint()\nChạy song song 8004 + 8005"]
    B["_connect_single_mcp_endpoint()\nGửi tools/list rồi RETURN NGAY\n(không chờ JSON-RPC trả lời)"]
    C{"Endpoint nào trả\ntools/list trước?"}
    D["8004 xong trước (10ms)\nready_event.set() bật SỚM\n(do hàm any() = True)"]
    E["chat() thấy ready == True\nChụp snapshot _current_turn_functions\n-> THIẾU 8005 (đến lúc 30ms)"]
    F["Cả 8004 & 8005 chậm hơn\nhoặc vượt init_event.wait(1.5s)"]
    G["ToolManager._cached_tools\nbị chốt thiếu tool cho cả phiên"]

    A ==> B ==> C
    C ==>|"Trường hợp 1"| D ==> E
    C ==>|"Trường hợp 2"| F ==> G

    style A fill:#1e3a8a,stroke:#60a5fa,stroke-width:2px,color:#ffffff
    style B fill:#78350f,stroke:#fbbf24,stroke-width:3px,color:#ffffff
    style D fill:#991b1b,stroke:#ef4444,stroke-width:3px,color:#ffffff
    style E fill:#7f1d1d,stroke:#f87171,stroke-width:3px,color:#ffffff
    style G fill:#7f1d1d,stroke:#f87171,stroke-width:3px,color:#ffffff
```

---

## 3. Các nguyên tắc thiết kế bắt buộc (Chuẩn thương mại)

Kế hoạch này tuân thủ nghiêm ngặt 4 trụ cột kiến trúc sau:

1. **Chia để trị (Divide and Conquer):**
   - Tách bạch vòng đời kết nối từng MCP Server đơn lẻ (`MCPEndpointClient`), bộ điều phối đa endpoint (`MultiMCPEndpointClient`), bộ quản lý cache tool (`ToolManager`), và luồng hội thoại (`ConnectionHandler`). Xử lý dứt điểm từng tầng thay vì vá chắp vá.
2. **Module hóa & Không phá vỡ cấu trúc độc lập (Zero Breaking Changes):**
   - Giữ nguyên contract của `ToolExecutor`, `ServerPluginExecutor`, `DeviceMCPExecutor`, `ServerMCPExecutor`, và `MultiMCPEndpointClient` cho các module khác.
   - Các MCP server (`8004`, `8005`, hoặc N server mới sau này) phải vận hành hoàn toàn độc lập; server nào tắt/lỗi tuyệt đối không được ảnh hưởng đến server khác.
3. **Tư duy thiết kế chuẩn thương mại (Commercial-Grade Design):**
   - **Độ ổn định lâu dài & Cô lập lỗi (Bulkhead + Circuit Breaker):**
     - Áp dụng **Fail-Fast Timeout** có giới hạn (`open_timeout=1.5s`, `tools_list_timeout=2.0s`).
     - Áp dụng **Circuit Breaker / Health Cooldown ngắn hạn** (ví dụ 15 giây) cho endpoint chết: nếu `8004` vừa fail liên tiếp, các phiên kết nối loa tiếp theo bỏ qua tức thì (`< 1ms`) trong thời gian cooldown thay vì phiên nào cũng lãng phí `1.5s` mở TCP socket vô ích, sau hết cooldown sẽ tự động thăm dò lại (auto-recovery).
     - Hỗ trợ lắng nghe `notifications/tools/list_changed` từ MCP server để cập nhật tool động trong phiên mà không cần ngắt kết nối loa.
   - **Tiết kiệm tài nguyên (RAM / CPU / Socket / Băng thông / Chi phí Token):**
     - **Chống rò rỉ tài nguyên (Resource Hygiene):** Hủy sạch background `_message_listener` task và đóng WebSocket khi handshake lỗi hoặc `cleanup()`; khi WebSocket đóng đột ngột phải **reject ngay** mọi `Future` đang chờ trong `call_results` (fail-fast thay vì treo 30s chờ `tool_call_timeout`).
     - **Tối ưu chi phí & độ trễ LLM:** Giữ nguyên cơ chế sắp xếp tất định và ghim `_current_turn_functions` theo từng turn để bảo toàn **90%+ Prompt KV-Cache Hit** trên DeepSeek, tránh gửi thừa hoặc xáo trộn thứ tự schema.
   - **Khả năng mở rộng (Scalability) & Quan sát (Observability):**
     - Hỗ trợ linh hoạt `1..N` MCP Endpoint qua danh sách cấu hình mà không hardcode port/tên; cảnh báo rõ nếu trùng tên tool giữa các nguồn; log có cấu trúc rõ thời gian nạp (`ms`), trạng thái từng endpoint và lý do lỗi.

---

## 4. Kiến trúc mục tiêu chuẩn Module hóa & Độc lập

```mermaid
flowchart TD
    U["1. UnifiedToolHandler\nTạo MultiMCPEndpointClient & gán SỚM\nvào conn.mcp_endpoint_client ngay từ đầu"]
    M["2. MultiMCPEndpointClient\nĐiều phối độc lập từng endpoint\n+ Circuit Breaker bỏ qua tức thì endpoint đang chết"]

    C1["3a. Client Port 8004\nopen_timeout = 1.5s\nwait_ready = 2.0s"]
    C2["3b. Client Port 8005\nopen_timeout = 1.5s\nwait_ready = 2.0s"]

    F1["Nếu 8004 OFF/Lỗi:\nFail nhanh <= 1.5s -> remove_client()\nĐánh dấu Cooldown 15s (lần sau skip <1ms)\nKHÔNG ẢNH HƯỞNG 8005"]
    F2["8005 ON (~10ms):\nNhận 2 tools -> refresh_tools() NGAY"]

    TM["4. ToolManager.refresh_tools()\nĐồng bộ cache tức thì & chống rò rỉ Future"]
    LLM["5. DeepSeek LLM\nNhận ĐỦ 2 tool SmartHome/Tuya\n(Bảo toàn 90%+ Prompt KV-Cache)"]

    U ==> M
    M ==> C1 ==> F1
    M ==> C2 ==> F2
    F1 -.->|"Đã cô lập hoàn toàn"| TM
    F2 ==> TM ==> LLM

    style U fill:#1e3a8a,stroke:#60a5fa,stroke-width:2px,color:#ffffff
    style M fill:#1e3a8a,stroke:#60a5fa,stroke-width:2px,color:#ffffff
    style F1 fill:#78350f,stroke:#fbbf24,stroke-width:2px,color:#ffffff
    style F2 fill:#14532d,stroke:#4ade80,stroke-width:3px,color:#ffffff
    style TM fill:#065f46,stroke:#34d399,stroke-width:3px,color:#ffffff
    style LLM fill:#14532d,stroke:#4ade80,stroke-width:3px,color:#ffffff
```

---

## 5. Kế hoạch triển khai theo từng giai đoạn có kiểm chứng

> **Quy tắc thực thi bắt buộc:** Phải hoàn thành 100% checklist và đạt tiêu chí **PASS** của giai đoạn hiện tại trước khi chuyển sang giai đoạn tiếp theo. Tuyệt đối không nhảy cóc hoặc gộp giai đoạn.

---

### Giai đoạn 1: Cô lập vòng đời từng MCP Endpoint & Circuit Breaker
**Phạm vi file:**
- `xiaozhi-esp32-server/main/xiaozhi-server/core/providers/tools/mcp_endpoint/mcp_endpoint_client.py`
- `xiaozhi-esp32-server/main/xiaozhi-server/core/providers/tools/mcp_endpoint/mcp_endpoint_handler.py`

**Checklist hạng mục:**
- [x] **1.1** Trong `MCPEndpointClient`, bổ sung cơ chế chờ bất đồng bộ không khóa event loop (`_async_ready_event` + `wait_ready(timeout=2.0)`), đồng bộ với `set_ready(status)`.
- [x] **1.2** Chống rò rỉ tài nguyên (Resource Hygiene):
  - Lưu reference `_listener_task` trong `MCPEndpointClient`; trong `close()` hủy task sạch sẽ nếu còn chạy và đóng WebSocket.
  - Trong `finally` của `_message_listener()`, **reject ngay** tất cả `Future` còn treo trong `call_results` với lỗi kết nối đóng (fail-fast, không để caller treo chờ hết 30s timeout).
- [x] **1.3** Trong `MultiMCPEndpointClient`, bổ sung quản lý pha khởi tạo (`_initializing`, `begin_init()`, `finish_init()`), làm `add_client()` idempotent và thêm `remove_client()` để gỡ sạch client lỗi.
- [x] **1.4** Cập nhật thuộc tính `MultiMCPEndpointClient.ready` và `handle_mcp_endpoint_message`:
  - Không bật `ready` / `ready_event` sớm khi `_initializing == True` để một endpoint nhanh (`8004`) không cướp cờ ready của endpoint đến sau (`8005`), đồng thời vẫn giữ tương thích ngược khi khởi tạo thủ công ngoài `connect_mcp_endpoint`.
  - Bổ sung xử lý `notifications/tools/list_changed` để tự động gửi lại `tools/list` và làm mới `ToolManager` nếu server MCP cập nhật danh sách tool động.
- [x] **1.5** Triển khai **Endpoint Health Cooldown (Circuit Breaker nhẹ chuẩn thương mại)** theo URL chuẩn hóa (bỏ query `device_id`/`user_id`):
  - Nếu một endpoint URL thất bại kết nối (`ConnectionRefusedError`, `TimeoutError`), ghi nhận trạng thái tạm ngưng (cooldown 15 giây) để các phiên kết nối mới trong 15 giây đó bỏ qua tức thì `< 1ms` thay vì mỗi phiên đều chờ `1.5s`; tự động thử lại khi hết cooldown.
- [x] **1.6** Trong `_connect_single_mcp_endpoint()` & `connect_mcp_endpoint()`:
  - Dùng `websockets.connect(url, open_timeout=1.5)`.
  - Gán sớm `conn.mcp_endpoint_client = multi_client` trước `asyncio.gather(...)`; mỗi client đăng ký ngay khi mở socket và tự `remove_client()` + `close()` nếu handshake lỗi.
  - Đợi `await mcp_client.wait_ready(timeout=2.0)` trước khi kết thúc `_connect_single_mcp_endpoint()`.
  - Dùng `try ... finally: multi_client.finish_init()`. Nếu toàn bộ endpoint đều fail (`len(clients) == 0`), đặt lại `conn.mcp_endpoint_client = None` và trả `None`.

**Bài test & Tiêu chí PASS Giai đoạn 1:**
- **Bài test:**
  1. Unit test: `1 endpoint đóng` + `1 endpoint sống trả 2 tools` -> kiểm tra `connect_mcp_endpoint()` hoàn tất `<= 2.2s`, `multi_client` chứa đủ 2 tools của endpoint sống và không chứa endpoint chết.
  2. Unit test: `2 endpoint sống lệch độ trễ` (`0ms` và `200ms`) -> kiểm tra `ready` chỉ `True` sau khi cả 2 nạp xong tool.
  3. Unit test Circuit Breaker & Resource Hygiene: gọi lại endpoint chết lần 2 trong thời gian cooldown hoàn tất `< 50ms`; đóng WebSocket đột ngột khi đang có `call_results` đang chờ -> `Future` bị reject ngay lập tức `< 100ms` (không treo 30s).
- **Tiêu chí PASS:** 100% unit test Giai đoạn 1 pass, không treo event loop, không còn task/socket leak.

---

### Giai đoạn 2: Đồng bộ làm mới Cache công cụ & Điều phối chờ khởi tạo
**Phạm vi file:**
- `xiaozhi-esp32-server/main/xiaozhi-server/core/providers/tools/unified_tool_handler.py`
- `xiaozhi-esp32-server/main/xiaozhi-server/core/connection.py`

**Checklist hạng mục:**
- [x] **2.1** Trong `UnifiedToolHandler._initialize_mcp_endpoint()`, ngay sau khi gán `self.conn.mcp_endpoint_client = mcp_endpoint_client`, bắt buộc gọi `self.tool_manager.refresh_tools()` để xóa mọi snapshot cache cũ được tạo trong lúc chờ.
- [x] **2.2** Trong `ConnectionHandler.chat()` (`depth == 0`), nâng `self.func_handler.init_event.wait(timeout=2.5)` (đủ phủ `open_timeout=1.5s` + handshake `tools/list`, và vẫn thoát tức thì khi endpoint khỏe hoặc đang cooldown).
- [x] **2.3** Ngay sau bước chờ `self.mcp_endpoint_client.ready_event.wait(timeout=1.0)` trong `ConnectionHandler.chat()`, gọi `self.func_handler.upload_functions_desc()` nếu vừa phải chờ, đảm bảo `get_functions()` luôn đọc cache mới nhất.
- [x] **2.4** Kiểm tra giữ nguyên 100% cơ chế ghim `_current_turn_functions` ở `depth >= 1` và sắp xếp danh sách tool theo tên để bảo toàn DeepSeek KV-Cache Hit (`>= 90%`).

**Bài test & Tiêu chí PASS Giai đoạn 2:**
- **Bài test:**
  1. Chạy regression test `UnifiedToolHandler._initialize()` với `1 endpoint chết` + `1 endpoint sống` + một task song song mô phỏng `device_mcp` gọi `refresh_tools()` + `current_support_functions()` giữa chừng -> kiểm tra `handler.get_functions()` vẫn chứa đủ `smarthome_control` và `tuya_sync_devices`.
  2. Chạy toàn bộ suite hiện có `test_depth_tools_invariance.py` (4 test case KV-Cache invariance).
- **Tiêu chí PASS:** Toàn bộ test mới (race condition) và toàn bộ `test_depth_tools_invariance.py` đạt **100% PASSED**.

---

### Giai đoạn 3: Gia cố an toàn phòng thủ & Chống rò rỉ phía SmartHome MCP Hub
**Phạm vi file:**
- `xiaozhi-esp32-server/mcp_smarthome_hub/main.py`
- (Kiểm tra chỉ đọc `tools/smarthome_tool.py` để đánh giá tương thích schema)

**Checklist hạng mục:**
- [x] **3.1** Bổ sung `import uuid` vào đầu `mcp_smarthome_hub/main.py` để tránh lỗi `NameError` ở nhánh fallback dòng 215 khi client kết nối không gửi `device_id`/`mac` và bảng `speakers` trống.
- [x] **3.2** Kiểm tra lại `get_mcp_tools()` và log `tools/list` trong `mcp_smarthome_hub/main.py` đảm bảo giữ nguyên contract JSON-RPC 2.0 và xuất đủ 2 tool (`smarthome_control`, `tuya_sync_devices`).
- [x] **3.3** Ghi nhận schema `value` (`"type": ["string", "number"]`) trong `smarthome_tool.py`: giữ nguyên cho DeepSeek để đảm bảo Zero Breaking Changes (chỉ chuẩn hóa sang `string` nếu chuyển sang model OpenAI strict hơn).

**Bài test & Tiêu chí PASS Giai đoạn 3:**
- **Bài test:**
  1. Smoke test WebSocket `initialize` -> `tools/list` tới app `mcp_smarthome_hub` ở cả 2 trường hợp: **có `device_id`** và **không có `device_id` + DB rỗng**.
  2. Chạy suite unit test offline trong `xiaozhi-esp32-server/mcp_smarthome_hub/tests/` (loại trừ các test live cần thiết bị thật).
- **Tiêu chí PASS:** Port 8005 trả về đủ 2 tool trong cả 2 trường hợp, không phát sinh `NameError` hay lỗi 500.

---

### Giai đoạn 4: Kiểm thử tích hợp End-to-End
**Phạm vi:** Toàn hệ thống (`mcp_smarthome_hub` Port 8005 + `xiaozhi-server` Voice Cluster + Loa ESP32).

**Checklist hạng mục:**
- [x] **4.1** Chạy kiểm thử tích hợp nối `UnifiedToolHandler` của `xiaozhi-server` với cấu hình thực `[8004 (đang tắt), 8005 (đang chạy)]` -> xác nhận `get_functions()` trả về đủ `smarthome_control` và `tuya_sync_devices`.
- [x] **4.2** Restart cụm Voice Worker (`DUNG_VOICE_CLUSTER.bat` / `KHOI_DONG_VOICE_CLUSTER_4_WORKERS.bat` hoặc `1_KHOI_DONG_XIAOZHI_SERVER.bat`) để nạp code mới.
- [x] **4.3** Test trực tiếp trên loa ESP32:
  - [x] Kịch bản A: Chỉ bật Port `8005` (tắt Port `8004`), gọi `"Alexa"` -> hỏi về bóng đèn Tuya / yêu cầu đồng bộ Tuya.
  - [x] Kịch bản B: Bật cả Port `8004` và Port `8005`, gọi `"Alexa"` -> hỏi cả tra cứu Sunhouse (`8004`) lẫn điều khiển/đồng bộ Tuya (`8005`) và `query_status` thời gian thực.
  - [ ] Kịch bản C (tùy chọn kiểm tra nóng): Tắt đột ngột Port `8004` trong lúc hệ thống đang chạy, gọi `"Alexa"` nhiều lần liên tiếp -> kiểm tra từ lần thứ 2 trở đi khởi tạo tức thì (nhờ Circuit Breaker) và `8005` vẫn hoạt động bình thường.
- [x] **4.4** Đối chiếu lại `xiaozhi-esp32-server/main/xiaozhi-server/tmp/server.log` sau khi test loa thật (`ToolsCnt=45`, gọi đồng thời `sunhouse_sync_devices` + `tuya_sync_devices` + `smarthome_control`).

**Bài test & Tiêu chí PASS Giai đoạn 4:**
- **Tiêu chí PASS (Kịch bản A & C — 8004 tắt, 8005 bật):**
  - Trong `server.log`, dòng `当前支持的函数列表` sau `MCP接入点初始化成功` **bắt buộc có** `'smarthome_control'` và `'tuya_sync_devices'`.
  - `[CACHE_HIT_TRACKER]` đạt `ToolsCnt=42` (`40` + `2` tool từ `8005`).
  - LLM nhận diện và gọi đúng `tuya_sync_devices` hoặc `smarthome_control` khi nói lệnh Tuya/đồng bộ thiết bị Tuya.
- **Tiêu chí PASS (Kịch bản B — cả 8004 và 8005 đều bật):**
  - `[CACHE_HIT_TRACKER]` đạt `ToolsCnt=45` (`40` + `3` tool từ `8004` + `2` tool từ `8005`).
  - Cả hai nhóm tool Sunhouse RAG và Tuya SmartHome hoạt động ổn định, không mất tool ngẫu nhiên qua nhiều lần gọi `"Alexa"` liên tiếp.
