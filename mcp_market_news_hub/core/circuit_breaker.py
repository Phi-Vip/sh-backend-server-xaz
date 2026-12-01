"""Circuit Breaker độc lập theo từng nguồn dữ liệu (Provider/Source)."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Dict

from config.sources import CIRCUIT_BREAKER_COOLDOWN_SEC, CIRCUIT_BREAKER_THRESHOLD


class CircuitOpenError(RuntimeError):
    """Ném ra khi nguồn đang trong thời gian ngắt mạch (cooldown)."""

    def __init__(self, source: str, remaining_sec: float) -> None:
        self.source = source
        self.remaining_sec = remaining_sec
        super().__init__(f"Nguồn '{source}' đang tạm ngắt mạch còn {remaining_sec:.1f}s")


@dataclass
class _SourceBreakerState:
    failures: int = 0
    opened_at: float = 0.0
    state: str = "CLOSED"  # CLOSED | OPEN | HALF_OPEN
    last_error: str = ""


class CircuitBreakerRegistry:
    """Quản lý trạng thái Circuit Breaker cô lập cho từng nguồn web/API."""

    def __init__(
        self,
        threshold: int = CIRCUIT_BREAKER_THRESHOLD,
        cooldown_sec: float = CIRCUIT_BREAKER_COOLDOWN_SEC,
    ) -> None:
        self.threshold = max(1, threshold)
        self.cooldown_sec = max(1.0, cooldown_sec)
        self._states: Dict[str, _SourceBreakerState] = {}

    def ensure_allowed(self, source: str) -> None:
        """Kiểm tra xem nguồn có được phép gọi không; nếu đang OPEN thì ném CircuitOpenError."""
        st = self._states.get(source)
        if st is None or st.state != "OPEN":
            return

        elapsed = time.monotonic() - st.opened_at
        if elapsed >= self.cooldown_sec:
            st.state = "HALF_OPEN"
            return

        raise CircuitOpenError(source=source, remaining_sec=self.cooldown_sec - elapsed)

    def record_success(self, source: str) -> None:
        """Đặt lại trạng thái nguồn về CLOSED khi gọi thành công."""
        st = self._states.get(source)
        if st is not None:
            st.failures = 0
            st.opened_at = 0.0
            st.state = "CLOSED"
            st.last_error = ""

    def record_failure(self, source: str, error: str = "") -> None:
        """Ghi nhận lỗi và mở mạch nếu vượt ngưỡng threshold hoặc đang ở HALF_OPEN."""
        st = self._states.setdefault(source, _SourceBreakerState())
        st.failures += 1
        st.last_error = error[:200]
        if st.state == "HALF_OPEN" or st.failures >= self.threshold:
            st.state = "OPEN"
            st.opened_at = time.monotonic()

    def snapshot(self) -> Dict[str, Dict[str, Any]]:
        """Xuất trạng thái các nguồn phục vụ /health."""
        now = time.monotonic()
        out: Dict[str, Dict[str, Any]] = {}
        for source, st in self._states.items():
            remaining = max(0.0, self.cooldown_sec - (now - st.opened_at)) if st.state == "OPEN" else 0.0
            out[source] = {
                "state": st.state,
                "failures": st.failures,
                "cooldown_remaining_sec": round(remaining, 1),
                "last_error": st.last_error,
            }
        return out

    def reset(self) -> None:
        """Xóa trạng thái ngắt mạch (dùng trong test)."""
        self._states.clear()
