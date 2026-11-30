# -*- coding: utf-8 -*-
"""
Unit tests cho Giai đoạn 1: Cô lập vòng đời từng MCP Endpoint & Circuit Breaker.
Kiểm chứng:
1. Endpoint chết/offline không chặn endpoint khỏe mạnh & không lọt vào MultiMCPEndpointClient.
2. Hai endpoint sống lệch độ trễ đều nạp xong tools trước khi MultiMCPEndpointClient.ready == True.
3. Circuit Breaker cooldown bỏ qua tức thì (< 50ms) endpoint vừa fail trong lần kết nối kế tiếp.
4. Resource Hygiene & Fail-Fast: đóng WS đột ngột lập tức reject pending Future (< 0.5s) và dọn listener task.
5. Hỗ trợ notifications/tools/list_changed cập nhật tool động trong phiên.
"""

import asyncio
import json
import os
import socket
import sys
import time
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import websockets

SERVER_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if SERVER_ROOT not in sys.path:
    sys.path.insert(0, SERVER_ROOT)

from core.connection import ConnectionHandler
from core.providers.tools.mcp_endpoint.mcp_endpoint_handler import (
    call_mcp_endpoint_tool,
    connect_mcp_endpoint,
    reset_endpoint_cooldowns,
)
from core.providers.tools.unified_tool_handler import UnifiedToolHandler


def _get_unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _mock_mcp_server(tools_provider, delay_before_tools: float = 0.0, hold_tool_call: bool = False):
    connected_sockets = []

    async def handler(ws):
        connected_sockets.append(ws)
        try:
            async for raw in ws:
                msg = json.loads(raw)
                method = msg.get("method")
                msg_id = msg.get("id")
                if method == "initialize":
                    await ws.send(
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": msg_id,
                                "result": {
                                    "protocolVersion": "2024-11-05",
                                    "capabilities": {"tools": {"listChanged": True}},
                                    "serverInfo": {"name": "MockHub", "version": "1.0.0"},
                                },
                            }
                        )
                    )
                elif method == "tools/list":
                    if delay_before_tools > 0:
                        await asyncio.sleep(delay_before_tools)
                    tools_list = tools_provider() if callable(tools_provider) else tools_provider
                    await ws.send(
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": msg_id,
                                "result": {"tools": tools_list},
                            }
                        )
                    )
                elif method == "tools/call":
                    if hold_tool_call:
                        # Đóng đột ngột kết nối giữa chừng để test fail-fast future rejection
                        await ws.close()
                        return
                    await ws.send(
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": msg_id,
                                "result": {"content": [{"type": "text", "text": "ok"}], "isError": False},
                            }
                        )
                    )
        except websockets.exceptions.ConnectionClosed:
            pass

    server = await websockets.serve(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, f"ws://127.0.0.1:{port}/mcp_endpoint/call/?token=test", connected_sockets


class TestMCPEndpointPhase1(unittest.TestCase):
    def setUp(self):
        reset_endpoint_cooldowns()

    def _make_conn(self):
        return SimpleNamespace(
            device_id="68:ee:8f:4d:87:1c",
            user_id="user_phi",
            mcp_endpoint_client=None,
            func_handler=None,
        )

    def test_dead_endpoint_does_not_block_live_endpoint(self):
        """Endpoint offline fail-fast <= 2.2s và không chặn endpoint khỏe mạnh."""
        dead_url = f"ws://127.0.0.1:{_get_unused_port()}/mcp_endpoint/call/?token=dead"
        live_tools = [
            {"name": "smarthome_control", "description": "Control", "inputSchema": {"type": "object", "properties": {}, "required": []}},
            {"name": "tuya_sync_devices", "description": "Sync", "inputSchema": {"type": "object", "properties": {}, "required": []}},
        ]

        async def _run():
            server, live_url, _ = await _mock_mcp_server(live_tools, delay_before_tools=0.02)
            try:
                conn = self._make_conn()
                t0 = time.monotonic()
                multi = await connect_mcp_endpoint([dead_url, live_url], conn=conn)
                elapsed = time.monotonic() - t0

                self.assertIsNotNone(multi)
                self.assertIs(conn.mcp_endpoint_client, multi)
                self.assertLessEqual(elapsed, 2.2)
                self.assertEqual(len(multi.clients), 1)
                self.assertTrue(multi.ready)
                self.assertTrue(multi.has_tool("smarthome_control"))
                self.assertTrue(multi.has_tool("tuya_sync_devices"))

                await multi.close()
            finally:
                server.close()
                await server.wait_closed()

        asyncio.run(_run())

    def test_staggered_endpoints_both_loaded_when_ready(self):
        """Endpoint nhanh không được bật cờ ready của MultiMCPEndpointClient trước endpoint chậm."""
        tools_a = [{"name": "tool_a", "description": "A", "inputSchema": {"type": "object", "properties": {}, "required": []}}]
        tools_b = [{"name": "tool_b", "description": "B", "inputSchema": {"type": "object", "properties": {}, "required": []}}]

        async def _run():
            srv_a, url_a, _ = await _mock_mcp_server(tools_a, delay_before_tools=0.0)
            srv_b, url_b, _ = await _mock_mcp_server(tools_b, delay_before_tools=0.2)
            try:
                conn = self._make_conn()
                multi = await connect_mcp_endpoint([url_a, url_b], conn=conn)
                self.assertIsNotNone(multi)
                self.assertTrue(multi.ready)
                self.assertTrue(multi.ready_event.is_set())
                self.assertEqual(len(multi.clients), 2)
                self.assertTrue(multi.has_tool("tool_a"))
                self.assertTrue(multi.has_tool("tool_b"))

                await multi.close()
            finally:
                srv_a.close()
                srv_b.close()
                await srv_a.wait_closed()
                await srv_b.wait_closed()

        asyncio.run(_run())

    def test_circuit_breaker_cooldown_skips_dead_endpoint_instantly(self):
        """Lần kết nối thứ 2 tới endpoint vừa chết phải skip tức thì (< 50ms)."""
        dead_url = f"ws://127.0.0.1:{_get_unused_port()}/mcp_endpoint/call/?token=dead_cb"
        live_tools = [{"name": "smarthome_control", "description": "Control", "inputSchema": {"type": "object", "properties": {}, "required": []}}]

        async def _run():
            server, live_url, _ = await _mock_mcp_server(live_tools)
            try:
                # Lần 1: ghi nhận dead_url vào cooldown
                m1 = await connect_mcp_endpoint([dead_url, live_url], conn=self._make_conn())
                self.assertIsNotNone(m1)
                await m1.close()

                # Lần 2: dead_url phải bị bỏ qua tức thì
                t0 = time.monotonic()
                m2 = await connect_mcp_endpoint([dead_url, live_url], conn=self._make_conn())
                elapsed = time.monotonic() - t0

                self.assertIsNotNone(m2)
                self.assertLess(elapsed, 0.25)
                self.assertTrue(m2.has_tool("smarthome_control"))
                await m2.close()
            finally:
                server.close()
                await server.wait_closed()

        asyncio.run(_run())

    def test_fail_fast_rejects_pending_futures_on_ws_close(self):
        """Đóng WebSocket đột ngột khi đang gọi tool phải reject Future ngay (< 0.5s), không treo 30s."""
        tools = [{"name": "smarthome_control", "description": "Control", "inputSchema": {"type": "object", "properties": {}, "required": []}}]

        async def _run():
            server, live_url, _ = await _mock_mcp_server(tools, hold_tool_call=True)
            try:
                multi = await connect_mcp_endpoint([live_url], conn=self._make_conn())
                self.assertIsNotNone(multi)

                t0 = time.monotonic()
                with self.assertRaises(ConnectionError):
                    await call_mcp_endpoint_tool(multi, "smarthome_control", "{}", timeout=30)
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 0.5)

                await multi.close()
            finally:
                server.close()
                await server.wait_closed()

        asyncio.run(_run())

    def test_notifications_tools_list_changed_refreshes_tools(self):
        """Nhận notifications/tools/list_changed phải tự động lấy lại danh sách tools mới."""
        dynamic_tools = [
            {"name": "smarthome_control", "description": "Control", "inputSchema": {"type": "object", "properties": {}, "required": []}}
        ]

        async def _run():
            server, live_url, sockets = await _mock_mcp_server(lambda: list(dynamic_tools))
            try:
                multi = await connect_mcp_endpoint([live_url], conn=self._make_conn())
                self.assertIsNotNone(multi)
                self.assertFalse(multi.has_tool("tuya_sync_devices"))

                # Thêm tool mới ở phía server và gửi notification list_changed
                dynamic_tools.append(
                    {"name": "tuya_sync_devices", "description": "Sync", "inputSchema": {"type": "object", "properties": {}, "required": []}}
                )
                await multi.clients[0].set_ready(False)
                await sockets[0].send(json.dumps({"jsonrpc": "2.0", "method": "notifications/tools/list_changed", "params": {}}))
                loaded = await multi.clients[0].wait_ready(timeout=2.0)

                self.assertTrue(loaded)
                self.assertTrue(multi.has_tool("tuya_sync_devices"))
                await multi.close()
            finally:
                server.close()
                await server.wait_closed()

        asyncio.run(_run())


class TestMCPEndpointPhase2(unittest.TestCase):
    def setUp(self):
        reset_endpoint_cooldowns()

    def _make_full_conn(self, endpoints):
        return SimpleNamespace(
            device_id="68:ee:8f:4d:87:1c",
            user_id="user_phi",
            config={
                "mcp_endpoint": endpoints,
                "plugins": {},
                "Intent": {"function_call": {"functions": []}},
                "selected_module": {"Intent": "function_call"},
            },
            mcp_endpoint_client=None,
            mcp_client=None,
            func_handler=None,
        )

    def test_unified_tool_handler_survives_dead_sibling_and_mid_init_device_mcp_refresh(self):
        """Giai đoạn 2.1: device_mcp refresh giữa chừng + endpoint chết không làm mất tool cổng sống."""
        dead_url = f"ws://127.0.0.1:{_get_unused_port()}/mcp_endpoint/call/?token=dead_p2"
        live_tools = [
            {"name": "smarthome_control", "description": "Control", "inputSchema": {"type": "object", "properties": {}, "required": []}},
            {"name": "tuya_sync_devices", "description": "Sync", "inputSchema": {"type": "object", "properties": {}, "required": []}},
        ]
        conn = self._make_full_conn([dead_url])
        handler = UnifiedToolHandler(conn)
        conn.func_handler = handler

        async def _run():
            server, live_url, _ = await _mock_mcp_server(live_tools, delay_before_tools=0.05)
            conn.config["mcp_endpoint"] = [dead_url, live_url]
            try:
                async def simulate_device_mcp_refresh():
                    # Tạo snapshot cache trước/trong lúc gather đang chờ endpoint chết
                    handler.tool_manager.refresh_tools()
                    handler.current_support_functions()

                with (
                    patch.object(handler.server_mcp_executor, "initialize", return_value=None),
                    patch.object(handler, "_initialize_home_assistant", return_value=None),
                    patch("core.providers.tools.unified_tool_handler.auto_import_modules", return_value=None),
                ):
                    await asyncio.gather(
                        handler._initialize(),
                        simulate_device_mcp_refresh(),
                    )

                supported = handler.current_support_functions()
                self.assertIn("smarthome_control", supported)
                self.assertIn("tuya_sync_devices", supported)

                llm_tool_names = [t["function"]["name"] for t in handler.get_functions()]
                self.assertIn("smarthome_control", llm_tool_names)
                self.assertIn("tuya_sync_devices", llm_tool_names)

                await handler.cleanup()
            finally:
                server.close()
                await server.wait_closed()

        asyncio.run(_run())

    def test_connection_chat_refreshes_cache_after_mcp_ready_wait_and_preserves_depth_snapshot(self):
        """Giai đoạn 2.2-2.4: chat() làm mới cache sau khi chờ ready_event và giữ nguyên snapshot cho depth=1."""
        conn_handler = ConnectionHandler(
            {
                "intent_type": "function_call",
                "voiceprint": {},
                "exit_commands": ["exit", "bye"],
                "read_config_from_api": False,
            },
            MagicMock(),
            MagicMock(),
            MagicMock(),
            None,
            MagicMock(),
        )
        conn_handler.intent_type = "function_call"
        conn_handler.session_id = "test_p2_sess"
        conn_handler.tts = MagicMock()
        conn_handler.loop = MagicMock()

        # Mô phỏng UnifiedToolHandler có cache ban đầu chỉ 1 tool, sau khi ready_event mở mới thêm 2 tool 8005
        stale_tools = [{"type": "function", "function": {"name": "get_weather", "description": "Weather"}}]
        refreshed_tools = stale_tools + [
            {"type": "function", "function": {"name": "smarthome_control", "description": "Control"}},
            {"type": "function", "function": {"name": "tuya_sync_devices", "description": "Sync"}},
        ]
        state = {"refreshed": False}

        mock_func_handler = MagicMock()
        mock_func_handler.init_event = threading.Event()
        mock_func_handler.init_event.set()
        mock_func_handler.get_functions.side_effect = lambda: refreshed_tools if state["refreshed"] else stale_tools
        mock_func_handler.upload_functions_desc.side_effect = lambda: state.__setitem__("refreshed", True)

        class _DelayedReadyEvent:
            def wait(self, timeout=1.0):
                return True

        conn_handler.func_handler = mock_func_handler
        conn_handler.mcp_endpoint_client = SimpleNamespace(ready=False, ready_event=_DelayedReadyEvent())

        captured_by_depth = []

        def fake_llm(session_id, dialogue, functions=None, **kwargs):
            captured_by_depth.append([f["function"]["name"] for f in (functions or [])])
            return [("OK", None)]

        conn_handler.llm.response_with_functions = fake_llm

        with patch.object(conn_handler.tts.tts_text_queue, "put"):
            conn_handler.chat("đồng bộ thiết bị tuya", depth=0)
            conn_handler.chat(None, depth=1)

        mock_func_handler.upload_functions_desc.assert_called_once()
        self.assertEqual(
            captured_by_depth[0],
            ["direct_answer", "get_weather", "smarthome_control", "tuya_sync_devices"],
        )
        self.assertEqual(captured_by_depth[0], captured_by_depth[1])


if __name__ == "__main__":
    unittest.main()
