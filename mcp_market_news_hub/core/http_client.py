"""Async HTTP Client dùng chung với Connection Pool, Hard Timeout và Circuit Breaker."""

from __future__ import annotations

import logging
from typing import Any, Optional

import httpx

from config.sources import DEFAULT_HEADERS, DEFAULT_HTTP_TIMEOUT_SEC
from core.circuit_breaker import CircuitBreakerRegistry, CircuitOpenError

logger = logging.getLogger("MarketNewsHTTP")


class ManagedHTTPClient:
    """HTTP client tối ưu kết nối cho các provider, cô lập lỗi theo từng source."""

    def __init__(
        self,
        breaker: Optional[CircuitBreakerRegistry] = None,
        timeout_sec: float = DEFAULT_HTTP_TIMEOUT_SEC,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self.breaker = breaker or CircuitBreakerRegistry()
        self.timeout_sec = timeout_sec
        self._client = httpx.AsyncClient(
            headers=DEFAULT_HEADERS,
            follow_redirects=True,
            limits=httpx.Limits(max_connections=30, max_keepalive_connections=15),
            timeout=httpx.Timeout(timeout=timeout_sec, connect=min(1.2, timeout_sec)),
            transport=transport,
        )

    async def _request(
        self,
        method: str,
        url: str,
        source: str,
        json_body: Any = None,
        timeout_sec: Optional[float] = None,
        retries: int = 1,
    ) -> httpx.Response:
        """Thực hiện HTTP GET/POST có bảo vệ Circuit Breaker và retry 1 lần khi lỗi mạng tạm thời."""
        self.breaker.ensure_allowed(source)

        req_timeout = httpx.Timeout(
            timeout=timeout_sec or self.timeout_sec,
            connect=min(1.2, timeout_sec or self.timeout_sec),
        )
        last_exc: Optional[Exception] = None

        for attempt in range(retries + 1):
            try:
                resp = await self._client.request(
                    method,
                    url,
                    json=json_body,
                    timeout=req_timeout,
                )
                if resp.status_code >= 500 or resp.status_code in (403, 429):
                    raise httpx.HTTPStatusError(
                        f"HTTP {resp.status_code}",
                        request=resp.request,
                        response=resp,
                    )
                resp.raise_for_status()
                self.breaker.record_success(source)
                return resp
            except CircuitOpenError:
                raise
            except (httpx.ConnectError, httpx.RemoteProtocolError, httpx.ReadTimeout, httpx.ConnectTimeout) as exc:
                last_exc = exc
                if attempt < retries:
                    continue
                self.breaker.record_failure(source, str(exc))
                raise
            except Exception as exc:
                last_exc = exc
                self.breaker.record_failure(source, str(exc))
                raise

        assert last_exc is not None
        raise last_exc

    async def get(
        self,
        url: str,
        source: str,
        timeout_sec: Optional[float] = None,
        retries: int = 1,
    ) -> httpx.Response:
        """Thực hiện HTTP GET có bảo vệ Circuit Breaker và retry."""
        return await self._request("GET", url, source=source, timeout_sec=timeout_sec, retries=retries)

    async def get_text(self, url: str, source: str, timeout_sec: Optional[float] = None) -> str:
        """Lấy nội dung text/HTML/XML từ URL."""
        resp = await self.get(url, source=source, timeout_sec=timeout_sec)
        return resp.text

    async def get_json(self, url: str, source: str, timeout_sec: Optional[float] = None) -> Any:
        """Lấy và giải mã JSON từ URL."""
        resp = await self.get(url, source=source, timeout_sec=timeout_sec)
        return resp.json()

    async def post_json(
        self,
        url: str,
        source: str,
        json_body: Any,
        timeout_sec: Optional[float] = None,
    ) -> Any:
        """Thực hiện HTTP POST JSON có bảo vệ Circuit Breaker và trả về JSON."""
        resp = await self._request(
            "POST",
            url,
            source=source,
            json_body=json_body,
            timeout_sec=timeout_sec,
        )
        return resp.json()

    async def aclose(self) -> None:
        """Đóng connection pool khi server tắt."""
        await self._client.aclose()
