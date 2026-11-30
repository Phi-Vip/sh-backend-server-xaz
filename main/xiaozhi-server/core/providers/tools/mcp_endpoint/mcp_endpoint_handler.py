"""MCP接入点处理器"""

import json
import asyncio
import re
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import websockets
from config.logger import setup_logging
from .mcp_endpoint_client import MCPEndpointClient, MultiMCPEndpointClient

TAG = __name__
logger = setup_logging()

# Circuit Breaker nhẹ cho MCP Endpoint offline/lỗi liên tiếp (chuẩn thương mại):
# Tránh mỗi phiên loa kết nối mới đều mất 1.5s mở TCP tới cổng đang tắt.
MCP_ENDPOINT_COOLDOWN_SEC = 15.0
_endpoint_cooldowns: dict = {}


def _normalize_endpoint_key(url: str) -> str:
    """Chuẩn hóa URL endpoint (bỏ device_id/user_id) để theo dõi health/cooldown theo server."""
    parts = urlsplit(url)
    filtered_q = [
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k not in ("device_id", "user_id")
    ]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(filtered_q), ""))


def _is_endpoint_in_cooldown(url: str) -> bool:
    key = _normalize_endpoint_key(url)
    deadline = _endpoint_cooldowns.get(key)
    if deadline is None:
        return False
    if time.monotonic() < deadline:
        return True
    _endpoint_cooldowns.pop(key, None)
    return False


def _mark_endpoint_unhealthy(url: str, cooldown_sec: float = MCP_ENDPOINT_COOLDOWN_SEC):
    key = _normalize_endpoint_key(url)
    _endpoint_cooldowns[key] = time.monotonic() + cooldown_sec


def _clear_endpoint_cooldown(url: str):
    key = _normalize_endpoint_key(url)
    _endpoint_cooldowns.pop(key, None)


def reset_endpoint_cooldowns():
    """Xóa toàn bộ trạng thái cooldown (phục vụ kiểm thử hoặc reset thủ công)."""
    _endpoint_cooldowns.clear()


async def _connect_single_mcp_endpoint(
    url: str, conn=None, parent_multi=None
) -> MCPEndpointClient:
    """Kết nối tới một MCP endpoint URL đơn lẻ (độc lập, fail-fast)."""
    if not url or "你的" in url or url == "null":
        return None

    # Tự động chuyển tiếp Device ID / MAC thực tế của Loa ESP32 kết nối tới MCP Hub
    if conn and getattr(conn, "device_id", None):
        dev_id = str(conn.device_id).strip()
        if dev_id and "device_id" not in url:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}device_id={dev_id}"
    # Tự động chuyển tiếp User ID xác thực từ AuthToken AES-GCM xuống MCP Hub (Task 3.3)
    if conn and getattr(conn, "user_id", None):
        u_id = str(conn.user_id).strip()
        if u_id and "user_id" not in url:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}user_id={u_id}"

    if _is_endpoint_in_cooldown(url):
        logger.bind(tag=TAG).info(
            f"⏭️ Bỏ qua tức thì MCP endpoint đang trong cooldown {MCP_ENDPOINT_COOLDOWN_SEC}s: {_normalize_endpoint_key(url)}"
        )
        return None

    mcp_client = None
    t_start = time.monotonic()
    try:
        websocket = await websockets.connect(url, open_timeout=1.5)

        mcp_client = MCPEndpointClient(conn)
        mcp_client.endpoint_url = url
        mcp_client.parent_multi = parent_multi
        mcp_client.set_websocket(websocket)

        # Đăng ký ngay vào parent_multi để endpoint khỏe không bị chặn bởi endpoint lỗi/chậm
        if parent_multi is not None:
            parent_multi.add_client(mcp_client)

        # 启动消息监听器
        listener_task = asyncio.create_task(_message_listener(mcp_client))
        mcp_client.set_listener_task(listener_task)

        # 发送初始化消息
        await send_mcp_endpoint_initialize(mcp_client)

        # 发送初始化完成通知
        await send_mcp_endpoint_notification(mcp_client, "notifications/initialized")

        # 获取工具列表
        await send_mcp_endpoint_tools_list(mcp_client)

        # Chờ không đồng bộ đến khi nhận xong tools/list (tránh trả về trước khi tools kịp nạp)
        tools_loaded = await mcp_client.wait_ready(timeout=2.0)
        if not tools_loaded:
            logger.bind(tag=TAG).warning(
                f"MCP接入点 [{url}] 尚未在 2.0s 内返回工具列表，将在后台继续等待"
            )
        else:
            _clear_endpoint_cooldown(url)

        elapsed_ms = round((time.monotonic() - t_start) * 1000, 1)
        logger.bind(tag=TAG).info(f"MCP接入点连接成功 ({elapsed_ms}ms): {url}")
        return mcp_client

    except Exception as e:
        _mark_endpoint_unhealthy(url)
        if mcp_client is not None:
            if parent_multi is not None:
                parent_multi.remove_client(mcp_client)
            try:
                await mcp_client.close()
            except Exception:
                pass
        logger.bind(tag=TAG).error(f"连接MCP接入点失败 [{url}]: {e}")
        return None


async def connect_mcp_endpoint(mcp_endpoint_url, conn=None):
    """连接到MCP接入点（支持单URL字符串或多URL列表）"""
    if not mcp_endpoint_url:
        return None

    urls = []
    if isinstance(mcp_endpoint_url, list):
        for item in mcp_endpoint_url:
            if isinstance(item, str) and item.strip() and "你的" not in item and item != "null":
                urls.append(item.strip())
    elif isinstance(mcp_endpoint_url, str):
        if "你的" in mcp_endpoint_url or mcp_endpoint_url == "null":
            return None
        for u in re.split(r"[,;\n]", mcp_endpoint_url):
            u = u.strip()
            if u and "你的" not in u and u != "null":
                urls.append(u)
    else:
        return None

    if not urls:
        return None

    multi_client = MultiMCPEndpointClient(conn=conn)
    multi_client.begin_init()
    # Gắn sớm lên conn để các endpoint khỏe kết nối nhanh (vd: 8005) có thể cập nhật
    # ToolManager ngay, không bị nghẽn khi một endpoint khác đang offline/timeout.
    if conn is not None:
        conn.mcp_endpoint_client = multi_client

    try:
        tasks = [_connect_single_mcp_endpoint(u, conn, parent_multi=multi_client) for u in urls]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        for r in results:
            if isinstance(r, MCPEndpointClient):
                multi_client.add_client(r)
            elif isinstance(r, Exception):
                logger.bind(tag=TAG).error(f"Lỗi khi kết nối MCP endpoint: {r}")
    finally:
        multi_client.finish_init()

    connected_count = len(multi_client.clients)
    if connected_count == 0:
        if conn is not None and getattr(conn, "mcp_endpoint_client", None) is multi_client:
            conn.mcp_endpoint_client = None
        logger.bind(tag=TAG).error("Không kết nối được bất kỳ MCP endpoint nào!")
        return None

    logger.bind(tag=TAG).info(f"Đã kết nối thành công {connected_count}/{len(urls)} MCP endpoints.")
    return multi_client


async def _message_listener(mcp_client: MCPEndpointClient):
    """监听MCP接入点消息"""
    try:
        async for message in mcp_client.websocket:
            await handle_mcp_endpoint_message(mcp_client, message)
    except websockets.exceptions.ConnectionClosed:
        logger.bind(tag=TAG).info("MCP接入点连接已关闭")
    except asyncio.CancelledError:
        pass
    except Exception as e:
        logger.bind(tag=TAG).error(f"MCP接入点消息监听器错误: {e}")
    finally:
        await mcp_client.set_ready(False)
        await mcp_client.reject_all_pending_calls("MCP接入点连接已关闭")


async def handle_mcp_endpoint_message(mcp_client: MCPEndpointClient, message: str):
    """处理MCP接入点消息"""
    try:
        payload = json.loads(message)
        logger.bind(tag=TAG).debug(f"收到MCP接入点消息: {payload}")

        if not isinstance(payload, dict):
            logger.bind(tag=TAG).error("MCP接入点消息格式错误")
            return

        # Handle result
        if "result" in payload:
            result = payload["result"]
            # 安全地获取消息ID，如果为None则使用0
            msg_id_raw = payload.get("id")
            msg_id = int(msg_id_raw) if msg_id_raw is not None else 0

            # Check for tool call response first
            if msg_id in mcp_client.call_results:
                logger.bind(tag=TAG).debug(
                    f"收到工具调用响应，ID: {msg_id}, 结果: {result}"
                )
                await mcp_client.resolve_call_result(msg_id, result)
                return

            if msg_id == 1:  # mcpInitializeID
                logger.bind(tag=TAG).debug("收到MCP接入点初始化响应")
                if result is not None and isinstance(result, dict):
                    server_info = result.get("serverInfo")
                    if isinstance(server_info, dict):
                        name = server_info.get("name")
                        version = server_info.get("version")
                        logger.bind(tag=TAG).info(
                            f"MCP接入点服务器信息: name={name}, version={version}"
                        )
                else:
                    logger.bind(tag=TAG).warning(
                        "MCP接入点初始化响应结果为空或格式错误"
                    )
                return

            elif msg_id == 2:  # mcpToolsListID
                logger.bind(tag=TAG).debug("收到MCP接入点工具列表响应")
                if (
                    result is not None
                    and isinstance(result, dict)
                    and "tools" in result
                ):
                    tools_data = result["tools"]
                    if not isinstance(tools_data, list):
                        logger.bind(tag=TAG).error("工具列表格式错误")
                        return

                    logger.bind(tag=TAG).info(
                        f"MCP接入点支持的工具数量: {len(tools_data)}"
                    )

                    for i, tool in enumerate(tools_data):
                        if not isinstance(tool, dict):
                            continue

                        name = tool.get("name", "")
                        description = tool.get("description", "")
                        input_schema = {
                            "type": "object",
                            "properties": {},
                            "required": [],
                        }

                        if "inputSchema" in tool and isinstance(
                            tool["inputSchema"], dict
                        ):
                            schema = tool["inputSchema"]
                            input_schema["type"] = schema.get("type", "object")
                            input_schema["properties"] = schema.get("properties", {})
                            input_schema["required"] = [
                                s
                                for s in schema.get("required", [])
                                if isinstance(s, str)
                            ]

                        new_tool = {
                            "name": name,
                            "description": description,
                            "inputSchema": input_schema,
                        }
                        await mcp_client.add_tool(new_tool)
                        logger.bind(tag=TAG).debug(f"MCP接入点工具 #{i+1}: {name}")

                    # 替换所有工具描述中的工具名称
                    for tool_data in mcp_client.tools.values():
                        if "description" in tool_data:
                            description = tool_data["description"]
                            # 遍历所有工具名称进行替换
                            for (
                                sanitized_name,
                                original_name,
                            ) in mcp_client.name_mapping.items():
                                description = description.replace(
                                    original_name, sanitized_name
                                )
                            tool_data["description"] = description

                    next_cursor = (
                        result.get("nextCursor", "") if result is not None else ""
                    )
                    if next_cursor:
                        logger.bind(tag=TAG).info(
                            f"有更多工具，nextCursor: {next_cursor}"
                        )
                        await send_mcp_endpoint_tools_list_continue(
                            mcp_client, next_cursor
                        )
                    else:
                        await mcp_client.set_ready(True)
                        if (
                            hasattr(mcp_client, "parent_multi")
                            and mcp_client.parent_multi
                            and not getattr(mcp_client.parent_multi, "_initializing", False)
                        ):
                            mcp_client.parent_multi.ready_event.set()
                        logger.bind(tag=TAG).info(
                            f"MCP接入点 [{getattr(mcp_client, 'endpoint_url', '')}] 所有工具已获取，客户端准备就绪"
                        )

                        # 刷新工具缓存，确保MCP接入点工具被包含在函数列表中
                        if (
                            hasattr(mcp_client, "conn")
                            and mcp_client.conn
                            and hasattr(mcp_client.conn, "func_handler")
                            and mcp_client.conn.func_handler
                        ):
                            mcp_client.conn.func_handler.tool_manager.refresh_tools()
                            mcp_client.conn.func_handler.current_support_functions()

                        logger.bind(tag=TAG).info(
                            f"MCP接入点工具获取完成，共 {len(mcp_client.tools)} 个工具"
                        )
                else:
                    logger.bind(tag=TAG).warning(
                        "MCP接入点工具列表响应结果为空或格式错误"
                    )
                return

        # Handle method calls (requests from the endpoint)
        elif "method" in payload:
            method = payload["method"]
            logger.bind(tag=TAG).info(f"收到MCP接入点请求: {method}")
            if method == "notifications/tools/list_changed":
                logger.bind(tag=TAG).info("🔄 Nhận notifications/tools/list_changed -> Tự động làm mới tools/list")
                await send_mcp_endpoint_tools_list(mcp_client)

        elif "error" in payload:
            error_data = payload["error"]
            error_msg = error_data.get("message", "未知错误")
            logger.bind(tag=TAG).error(f"收到MCP接入点错误响应: {error_msg}")

            # 安全地获取消息ID，如果为None则使用0
            msg_id_raw = payload.get("id")
            msg_id = int(msg_id_raw) if msg_id_raw is not None else 0

            if msg_id in mcp_client.call_results:
                await mcp_client.reject_call_result(
                    msg_id, Exception(f"MCP接入点错误: {error_msg}")
                )

    except json.JSONDecodeError as e:
        logger.bind(tag=TAG).error(f"MCP接入点消息JSON解析失败: {e}")
    except Exception as e:
        logger.bind(tag=TAG).error(f"处理MCP接入点消息时出错: {e}")
        import traceback

        logger.bind(tag=TAG).error(f"错误详情: {traceback.format_exc()}")


async def send_mcp_endpoint_initialize(mcp_client: MCPEndpointClient):
    """发送MCP接入点初始化消息"""
    payload = {
        "jsonrpc": "2.0",
        "id": 1,  # mcpInitializeID
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {
                "roots": {"listChanged": True},
                "sampling": {},
            },
            "clientInfo": {
                "name": "XiaozhiMCPEndpointClient",
                "version": "1.0.0",
            },
        },
    }
    message = json.dumps(payload)
    logger.bind(tag=TAG).info("发送MCP接入点初始化消息")
    await mcp_client.send_message(message)


async def send_mcp_endpoint_notification(mcp_client: MCPEndpointClient, method: str):
    """发送MCP接入点通知消息"""
    payload = {
        "jsonrpc": "2.0",
        "method": method,
        "params": {},
    }
    message = json.dumps(payload)
    logger.bind(tag=TAG).debug(f"发送MCP接入点通知: {method}")
    await mcp_client.send_message(message)


async def send_mcp_endpoint_tools_list(mcp_client: MCPEndpointClient):
    """发送MCP接入点工具列表请求"""
    payload = {
        "jsonrpc": "2.0",
        "id": 2,  # mcpToolsListID
        "method": "tools/list",
    }
    message = json.dumps(payload)
    logger.bind(tag=TAG).debug("发送MCP接入点工具列表请求")
    await mcp_client.send_message(message)


async def send_mcp_endpoint_tools_list_continue(
    mcp_client: MCPEndpointClient, cursor: str
):
    """发送带有cursor的MCP接入点工具列表请求"""
    payload = {
        "jsonrpc": "2.0",
        "id": 2,  # mcpToolsListID (same ID for continuation)
        "method": "tools/list",
        "params": {"cursor": cursor},
    }
    message = json.dumps(payload)
    logger.bind(tag=TAG).info(f"发送带cursor的MCP接入点工具列表请求: {cursor}")
    await mcp_client.send_message(message)


async def call_mcp_endpoint_tool(
    mcp_client, tool_name: str, args: str = "{}", timeout: int = 30
):
    """
    调用指定的MCP接入点工具，并等待响应
    """
    if isinstance(mcp_client, MultiMCPEndpointClient):
        target_client = mcp_client.get_client_for_tool(tool_name)
        if not target_client:
            raise ValueError(f"Không tìm thấy MCP endpoint hỗ trợ công cụ '{tool_name}'")
        return await call_mcp_endpoint_tool(target_client, tool_name, args, timeout=timeout)

    if not await mcp_client.is_ready():
        raise RuntimeError("MCP接入点客户端尚未准备就绪")

    if not mcp_client.has_tool(tool_name):
        raise ValueError(f"工具 {tool_name} 不存在")

    tool_call_id = await mcp_client.get_next_id()
    result_future = asyncio.Future()
    await mcp_client.register_call_result_future(tool_call_id, result_future)

    # 处理参数
    try:
        if isinstance(args, str):
            # 确保字符串是有效的JSON
            if not args.strip():
                arguments = {}
            else:
                try:
                    # 尝试直接解析
                    arguments = json.loads(args)
                except json.JSONDecodeError:
                    # 如果解析失败，尝试合并多个JSON对象
                    try:
                        # 使用正则表达式匹配所有JSON对象
                        json_objects = re.findall(r"\{[^{}]*\}", args)
                        if len(json_objects) > 1:
                            # 合并所有JSON对象
                            merged_dict = {}
                            for json_str in json_objects:
                                try:
                                    obj = json.loads(json_str)
                                    if isinstance(obj, dict):
                                        merged_dict.update(obj)
                                except json.JSONDecodeError:
                                    continue
                            if merged_dict:
                                arguments = merged_dict
                            else:
                                raise ValueError(f"无法解析任何有效的JSON对象: {args}")
                        else:
                            raise ValueError(f"参数JSON解析失败: {args}")
                    except Exception as e:
                        logger.bind(tag=TAG).error(
                            f"参数JSON解析失败: {str(e)}, 原始参数: {args}"
                        )
                        raise ValueError(f"参数JSON解析失败: {str(e)}")
        elif isinstance(args, dict):
            arguments = args
        else:
            raise ValueError(f"参数类型错误，期望字符串或字典，实际类型: {type(args)}")

        # 确保参数是字典类型
        if not isinstance(arguments, dict):
            raise ValueError(f"参数必须是字典类型，实际类型: {type(arguments)}")

    except Exception as e:
        if not isinstance(e, ValueError):
            raise ValueError(f"参数处理失败: {str(e)}")
        raise e

    actual_name = mcp_client.name_mapping.get(tool_name, tool_name)
    params_dict = {"name": actual_name, "arguments": arguments}
    if hasattr(mcp_client, "conn") and getattr(mcp_client.conn, "user_id", None):
        params_dict["user_id"] = str(mcp_client.conn.user_id).strip()
    payload = {
        "jsonrpc": "2.0",
        "id": tool_call_id,
        "method": "tools/call",
        "params": params_dict,
    }

    message = json.dumps(payload)
    logger.bind(tag=TAG).info(
        f"发送MCP接入点工具调用请求: {actual_name}，参数: {json.dumps(arguments, ensure_ascii=False)}"
    )
    await mcp_client.send_message(message)

    try:
        # Wait for response or timeout
        raw_result = await asyncio.wait_for(result_future, timeout=timeout)
        logger.bind(tag=TAG).info(
            f"MCP接入点工具调用 {actual_name} 成功，原始结果: {raw_result}"
        )

        if isinstance(raw_result, dict):
            if raw_result.get("isError") is True:
                error_msg = raw_result.get(
                    "error", "工具调用返回错误，但未提供具体错误信息"
                )
                raise RuntimeError(f"工具调用错误: {error_msg}")

            content = raw_result.get("content")
            if isinstance(content, list) and len(content) > 0:
                if isinstance(content[0], dict) and "text" in content[0]:
                    # 直接返回文本内容，不进行JSON解析
                    return content[0]["text"]
        # 如果结果不是预期的格式，将其转换为字符串
        return str(raw_result)
    except asyncio.TimeoutError:
        await mcp_client.cleanup_call_result(tool_call_id)
        raise TimeoutError("工具调用请求超时")
    except Exception as e:
        await mcp_client.cleanup_call_result(tool_call_id)
        raise e
