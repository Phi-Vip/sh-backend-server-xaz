"""Tool Registry chuẩn MCP JSON-RPC 2.0 cho MCP Market & News Hub."""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable, Dict, List, Optional

logger = logging.getLogger("MarketNewsTools")


class ToolRegistry:
    """Đăng ký và điều phối các MCP tool theo schema JSON-RPC 2.0."""

    def __init__(self) -> None:
        self._schemas: Dict[str, Dict[str, Any]] = {}
        self._handlers: Dict[str, Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]]] = {}

    def register(
        self,
        name: str,
        description: str,
        input_schema: Dict[str, Any],
        handler: Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]],
    ) -> None:
        """Đăng ký một tool MCP với schema và hàm xử lý async."""
        self._schemas[name] = {
            "name": name,
            "description": description,
            "inputSchema": input_schema,
        }
        self._handlers[name] = handler
        logger.info(f"Đã đăng ký MCP tool: {name}")

    def list_tools(self) -> List[Dict[str, Any]]:
        """Trả danh sách đặc tả tool phục vụ JSON-RPC tools/list."""
        return list(self._schemas.values())

    def has_tool(self, name: str) -> bool:
        return name in self._handlers

    async def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Thực thi tool đã đăng ký và chuẩn hóa payload kết quả MCP."""
        handler = self._handlers.get(name)
        if handler is None:
            return {
                "content": [{"type": "text", "text": f"Công cụ '{name}' không tồn tại trên máy chủ."}],
                "structured_data": {"success": False, "error": "TOOL_NOT_FOUND"},
                "isError": True,
            }

        try:
            result = await handler(arguments or {})
            text = result.get("voice_text") or result.get("message") or "Đã xử lý xong."
            is_err = not bool(result.get("success", True))
            return {
                "content": [{"type": "text", "text": text}],
                "structured_data": result,
                "isError": is_err,
            }
        except Exception as exc:
            logger.error(f"Lỗi thực thi tool '{name}': {exc}", exc_info=True)
            return {
                "content": [{"type": "text", "text": f"Đã xảy ra lỗi nội bộ khi tra cứu: {exc}"}],
                "structured_data": {"success": False, "error": str(exc)},
                "isError": True,
            }
