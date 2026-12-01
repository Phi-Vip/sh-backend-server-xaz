"""Memory TTL Cache với Single-Flight Coalescing và TTL động theo giờ giao dịch."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

from config.sources import CACHE_TTL_SECONDS

VN_TZ = timezone(timedelta(hours=7))


def get_vn_stock_ttl(now_vn: Optional[datetime] = None) -> int:
    """Trả về TTL ngắn (20s) trong giờ giao dịch chứng khoán VN (09:00-15:00 T2-T6) và dài (600s) ngoài giờ."""
    current = now_vn.astimezone(VN_TZ) if now_vn else datetime.now(VN_TZ)
    is_weekday = current.weekday() < 5
    minutes = current.hour * 60 + current.minute
    in_session = is_weekday and (9 * 60 <= minutes <= 15 * 60)
    return CACHE_TTL_SECONDS["stock_in_hours"] if in_session else CACHE_TTL_SECONDS["stock_off_hours"]


class TTLCache:
    """Bộ nhớ đệm theo TTL hỗ trợ gom các request trùng key đang chạy song song (Single-Flight)."""

    def __init__(self) -> None:
        self._store: Dict[str, Tuple[float, Any]] = {}
        self._in_flight: Dict[str, asyncio.Future[Any]] = {}
        self.hits: int = 0
        self.misses: int = 0
        self.coalesced: int = 0

    def get(self, key: str) -> Tuple[bool, Any]:
        """Lấy giá trị từ cache nếu chưa hết hạn; trả về (found, value)."""
        entry = self._store.get(key)
        if entry is None:
            return False, None
        expires_at, value = entry
        if time.monotonic() >= expires_at:
            self._store.pop(key, None)
            return False, None
        return True, value

    def set(self, key: str, value: Any, ttl_sec: float) -> None:
        """Lưu giá trị vào cache với thời gian sống ttl_sec."""
        if ttl_sec <= 0:
            return
        self._store[key] = (time.monotonic() + ttl_sec, value)

    def invalidate(self, key: str) -> None:
        """Xóa một key khỏi cache."""
        self._store.pop(key, None)

    def clear(self) -> None:
        """Xóa sạch toàn bộ cache (dùng cho test hoặc reset thủ công)."""
        self._store.clear()

    async def get_or_load(
        self,
        key: str,
        ttl_sec: float,
        loader: Callable[[], Awaitable[Any]],
    ) -> Tuple[Any, bool]:
        """Trả kết quả cache hoặc thực thi loader duy nhất 1 lần cho mọi caller trùng key.

        Returns:
            Tuple (data, cache_hit)
        """
        found, cached = self.get(key)
        if found:
            self.hits += 1
            return cached, True

        existing_future = self._in_flight.get(key)
        if existing_future is not None:
            self.coalesced += 1
            data = await asyncio.shield(existing_future)
            return data, True

        self.misses += 1
        loop = asyncio.get_running_loop()
        flight_future: asyncio.Future[Any] = loop.create_future()
        self._in_flight[key] = flight_future

        try:
            data = await loader()
            self.set(key, data, ttl_sec)
            if not flight_future.done():
                flight_future.set_result(data)
            return data, False
        except BaseException as exc:
            if not flight_future.done():
                flight_future.set_exception(exc)
                # Tránh warning "Future exception was never retrieved" nếu không có follower
                flight_future.exception()
            raise
        finally:
            self._in_flight.pop(key, None)

    def stats(self) -> Dict[str, Any]:
        """Thống kê phục vụ /health."""
        now = time.monotonic()
        active_keys = sum(1 for exp, _ in self._store.values() if exp > now)
        return {
            "active_keys": active_keys,
            "in_flight": len(self._in_flight),
            "hits": self.hits,
            "misses": self.misses,
            "coalesced": self.coalesced,
        }
