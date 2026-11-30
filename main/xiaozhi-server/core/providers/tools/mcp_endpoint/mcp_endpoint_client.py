"""MCP接入点客户端定义"""

import asyncio
import threading
from concurrent.futures import Future
from core.utils.util import sanitize_tool_name
from config.logger import setup_logging

TAG = __name__
logger = setup_logging()


class MCPEndpointClient:
    """MCP接入点客户端，用于管理MCP接入点状态和工具"""

    def __init__(self, conn=None):
        self.conn = conn
        self.tools = {}  # sanitized_name -> tool_data
        self.name_mapping = {}
        self.ready = False
        self.ready_event = threading.Event()
        self._async_ready_event = None
        self.call_results = {}  # To store Futures for tool call responses
        self.next_id = 1
        self.lock = asyncio.Lock()
        self._cached_available_tools = None  # Cache for get_available_tools
        self.websocket = None  # WebSocket连接
        self._listener_task = None
        self.endpoint_url = None
        self.parent_multi = None

    def has_tool(self, name: str) -> bool:
        return name in self.tools

    def get_available_tools(self) -> list:
        # Check if the cache is valid
        if self._cached_available_tools is not None:
            return self._cached_available_tools

        # If cache is not valid, regenerate the list
        result = []
        for tool_name, tool_data in self.tools.items():
            function_def = {
                "name": tool_name,
                "description": tool_data["description"],
                "parameters": {
                    "type": tool_data["inputSchema"].get("type", "object"),
                    "properties": tool_data["inputSchema"].get("properties", {}),
                    "required": tool_data["inputSchema"].get("required", []),
                },
            }
            result.append({"type": "function", "function": function_def})

        self._cached_available_tools = result  # Store the generated list in cache
        return result

    async def is_ready(self) -> bool:
        async with self.lock:
            return self.ready

    async def set_ready(self, status: bool):
        async with self.lock:
            self.ready = status
            if status:
                self.ready_event.set()
                if self._async_ready_event is not None:
                    self._async_ready_event.set()
            else:
                self.ready_event.clear()
                if self._async_ready_event is not None:
                    self._async_ready_event.clear()

    async def wait_ready(self, timeout: float = 2.0) -> bool:
        """Chờ không đồng bộ đến khi nhận xong danh sách tools hoặc hết timeout."""
        async with self.lock:
            if self.ready:
                return True
            if self._async_ready_event is None:
                self._async_ready_event = asyncio.Event()
            event = self._async_ready_event
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False

    async def add_tool(self, tool_data: dict):
        async with self.lock:
            sanitized_name = sanitize_tool_name(tool_data["name"])
            self.tools[sanitized_name] = tool_data
            self.name_mapping[sanitized_name] = tool_data["name"]
            self._cached_available_tools = (
                None  # Invalidate the cache when a tool is added
            )

    async def get_next_id(self) -> int:
        async with self.lock:
            current_id = self.next_id
            self.next_id += 1
            return current_id

    async def register_call_result_future(self, id: int, future: Future):
        async with self.lock:
            self.call_results[id] = future

    async def resolve_call_result(self, id: int, result: any):
        async with self.lock:
            if id in self.call_results:
                future = self.call_results.pop(id)
                if not future.done():
                    future.set_result(result)

    async def reject_call_result(self, id: int, exception: Exception):
        async with self.lock:
            if id in self.call_results:
                future = self.call_results.pop(id)
                if not future.done():
                    future.set_exception(exception)

    async def cleanup_call_result(self, id: int):
        async with self.lock:
            if id in self.call_results:
                self.call_results.pop(id)

    async def reject_all_pending_calls(self, reason: str = "MCP endpoint connection closed"):
        """Fail-fast: từ chối ngay mọi Future đang chờ khi kết nối WebSocket bị đóng."""
        async with self.lock:
            pending_ids = list(self.call_results.keys())
            for call_id in pending_ids:
                future = self.call_results.pop(call_id)
                if not future.done():
                    future.set_exception(ConnectionError(reason))

    def set_websocket(self, websocket):
        """设置WebSocket连接"""
        self.websocket = websocket

    def set_listener_task(self, task):
        """Lưu tham chiếu task lắng nghe để hủy sạch sẽ khi đóng kết nối."""
        self._listener_task = task

    async def send_message(self, message: str):
        """发送消息到MCP接入点"""
        if self.websocket:
            await self.websocket.send(message)
        else:
            raise RuntimeError("WebSocket连接未建立")

    async def close(self):
        """关闭WebSocket连接 và dọn sạch listener task + pending futures."""
        await self.set_ready(False)
        await self.reject_all_pending_calls("MCP endpoint client closed")
        if self.websocket:
            try:
                await self.websocket.close()
            finally:
                self.websocket = None
        if self._listener_task and not self._listener_task.done():
            try:
                current_task = asyncio.current_task()
            except RuntimeError:
                current_task = None
            if self._listener_task is not current_task:
                self._listener_task.cancel()
                try:
                    await self._listener_task
                except (asyncio.CancelledError, Exception):
                    pass
        self._listener_task = None


class MultiMCPEndpointClient:
    """MCP接入点客户端管理器，支持同时连接多个MCP Server（Đa Endpoint MCP Hub）"""

    def __init__(self, conn=None):
        self.conn = conn
        self.clients = []  # List[MCPEndpointClient]
        self.ready_event = threading.Event()
        self.lock = asyncio.Lock()
        self._initializing = False

    def begin_init(self):
        """Đánh dấu đang trong pha kết nối đồng thời nhiều MCP endpoint."""
        self._initializing = True
        self.ready_event.clear()

    def finish_init(self):
        """Kết thúc pha kết nối nhiều MCP endpoint và mở khóa ready_event nếu có client sẵn sàng."""
        self._initializing = False
        if any(c.ready for c in self.clients):
            self.ready_event.set()

    def add_client(self, client: MCPEndpointClient):
        """Thêm một MCP Client vào danh sách quản lý (idempotent)."""
        if client not in self.clients:
            self.clients.append(client)
        if self.conn and not client.conn:
            client.conn = self.conn
        client.parent_multi = self
        if not self._initializing and client.ready:
            self.ready_event.set()

    def remove_client(self, client: MCPEndpointClient):
        """Gỡ bỏ một MCP Client lỗi khỏi danh sách quản lý."""
        if client in self.clients:
            self.clients.remove(client)

    def has_tool(self, name: str) -> bool:
        """Kiểm tra xem bất kỳ MCP server nào có công cụ này không"""
        for client in self.clients:
            if client.has_tool(name):
                return True
        return False

    def get_client_for_tool(self, name: str):
        """Tìm MCP Client sở hữu công cụ được gọi"""
        for client in self.clients:
            if client.has_tool(name):
                return client
        return None

    def get_available_tools(self) -> list:
        """Tổng hợp danh sách công cụ từ tất cả các MCP Server đang kết nối"""
        all_tools = []
        seen_names = set()
        for client in self.clients:
            for tool in client.get_available_tools():
                func_name = tool.get("function", {}).get("name")
                if func_name and func_name not in seen_names:
                    seen_names.add(func_name)
                    all_tools.append(tool)
        return all_tools

    @property
    def ready(self) -> bool:
        if self._initializing or not self.clients:
            return False
        return any(c.ready for c in self.clients)

    @property
    def tools(self) -> dict:
        combined = {}
        for client in self.clients:
            combined.update(client.tools)
        return combined

    @property
    def name_mapping(self) -> dict:
        combined = {}
        for client in self.clients:
            combined.update(client.name_mapping)
        return combined

    async def is_ready(self) -> bool:
        if not self.clients:
            return False
        for client in self.clients:
            if await client.is_ready():
                return True
        return False

    async def close(self):
        """Đóng tất cả kết nối MCP WebSocket"""
        for client in self.clients:
            try:
                await client.close()
            except Exception as e:
                logger.bind(tag=TAG).error(f"Đóng kết nối MCP endpoint thất bại: {e}")
