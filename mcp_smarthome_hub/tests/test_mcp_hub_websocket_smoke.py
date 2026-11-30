# -*- coding: utf-8 -*-
"""
Smoke test WebSocket cho Giai đoạn 3 (mcp_smarthome_hub):
1. Kết nối WS có `device_id` -> initialize -> tools/list trả đủ 2 tool.
2. Kết nối WS KHÔNG có `device_id` + DB rỗng -> không lỗi NameError (`uuid`), trả đủ 2 tool.
"""

import asyncio
import json
import os
import sys
from aiohttp.test_utils import TestClient, TestServer
import pytest

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
HUB_DIR = os.path.abspath(os.path.join(CURRENT_DIR, ".."))
if HUB_DIR not in sys.path:
    sys.path.insert(0, HUB_DIR)

import main as hub_main
from storage.db import SmartHomeDAL


def test_mcp_hub_websocket_tools_list_with_and_without_device_id(tmp_path, monkeypatch):
    """Kiểm chứng initialize -> tools/list trên app mcp_smarthome_hub với cả DB rỗng & có device_id."""
    empty_dal = SmartHomeDAL(db_url=f"sqlite:///{tmp_path / 'empty_smoke.db'}")
    empty_dal.init_db()

    monkeypatch.setattr(hub_main, "default_dal", empty_dal)
    monkeypatch.setattr(hub_main, "tuya_client", None)
    monkeypatch.setenv("SMARTHOME_MCP_TOKEN", "smarthome_secret_token")

    async def _run():
        app = hub_main.create_app()
        async with TestClient(TestServer(app)) as client:
            for path in (
                "/mcp_endpoint/call/?token=smarthome_secret_token&device_id=68:ee:8f:4d:87:1c",
                "/mcp_endpoint/call/?token=smarthome_secret_token",
            ):
                async with client.ws_connect(path) as ws:
                    await ws.send_str(
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": 1,
                                "method": "initialize",
                                "params": {"clientInfo": {"name": "SmokeTest", "version": "1.0"}},
                            }
                        )
                    )
                    init_resp = json.loads(await ws.receive_str())
                    assert init_resp["id"] == 1
                    assert init_resp["result"]["serverInfo"]["name"] == "SmartHome-IoT-MCP-Hub"

                    await ws.send_str(
                        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
                    )
                    await ws.send_str(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}))

                    tools_resp = json.loads(await ws.receive_str())
                    assert tools_resp["id"] == 2
                    tool_names = [t["name"] for t in tools_resp["result"]["tools"]]
                    assert tool_names == ["smarthome_control", "tuya_sync_devices"]

    asyncio.run(_run())
