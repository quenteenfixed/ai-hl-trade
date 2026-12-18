from __future__ import annotations

import asyncio
import time
from typing import Literal


class RateLimitDegradedError(Exception):
    """Raised when non-critical requests are shed due to high rate-limit usage."""


class WeightRateLimiter:
    """Token-bucket rate limiter enforcing Hyperliquid's 1200 weight/min budget.

    When consumed weight exceeds ``degrade_ratio`` (default 80%), low-priority
    requests are shed so critical order-routing and risk-monitoring calls stay
    unblocked.
    """

    def __init__(
        self,
        max_weight: int = 1200,
        window_seconds: float = 60.0,
        degrade_ratio: float = 0.80,
    ) -> None:
        if max_weight <= 0:
            raise ValueError("max_weight must be positive")
        if not (0.0 < degrade_ratio <= 1.0):
            raise ValueError("degrade_ratio must be in (0, 1]")

        self.max_weight = float(max_weight)
        self.window_seconds = float(window_seconds)
        self.degrade_ratio = float(degrade_ratio)
        self.refill_rate = self.max_weight / self.window_seconds
        self._tokens = float(max_weight)
        self._last_refill = time.monotonic()
        self._lock = asyncio.Lock()

    def _refill(self) -> None:
        now = time.monotonic()
        elapsed = max(0.0, now - self._last_refill)
        if elapsed > 0:
            self._tokens = min(self.max_weight, self._tokens + elapsed * self.refill_rate)
            self._last_refill = now

    @property
    def available_weight(self) -> float:
        """Current available weight tokens (approximate without lock)."""
        now = time.monotonic()
        elapsed = max(0.0, now - self._last_refill)
        return min(self.max_weight, self._tokens + elapsed * self.refill_rate)

    @property
    def usage_ratio(self) -> float:
        """Fraction of weight budget currently consumed, in [0.0, 1.0]."""
        return max(0.0, min(1.0, 1.0 - (self.available_weight / self.max_weight)))

    @property
    def is_degraded(self) -> bool:
        """True when usage_ratio >= degrade_ratio."""
        return self.usage_ratio >= self.degrade_ratio

    async def try_acquire(
        self,
        weight: int = 1,
        priority: Literal["critical", "normal", "low"] = "normal",
    ) -> bool:
        """Attempt to acquire ``weight`` tokens without waiting."""
        if weight <= 0:
            return True
        if weight > self.max_weight:
            raise ValueError(f"Requested weight {weight} exceeds max_weight {self.max_weight}")

        async with self._lock:
            self._refill()
            used_ratio = 1.0 - (self._tokens / self.max_weight)
            if priority == "low" and used_ratio >= self.degrade_ratio:
                return False
            if self._tokens >= weight:
                self._tokens -= weight
                return True
            return False

    async def acquire(
        self,
        weight: int = 1,
        priority: Literal["critical", "normal", "low"] = "normal",
    ) -> None:
        """Acquire ``weight`` tokens, sleeping if necessary.

        Low-priority requests raise ``RateLimitDegradedError`` when usage exceeds
        ``degrade_ratio`` so background polling yields to trading & risk traffic.
        """
        if weight <= 0:
            return
        if weight > self.max_weight:
            raise ValueError(f"Requested weight {weight} exceeds max_weight {self.max_weight}")

        while True:
            async with self._lock:
                self._refill()
                used_ratio = 1.0 - (self._tokens / self.max_weight)
                if priority == "low" and used_ratio >= self.degrade_ratio:
                    raise RateLimitDegradedError(
                        f"Rate limit usage {used_ratio:.1%} >= {self.degrade_ratio:.0%}; "
                        "shedding low-priority request"
                    )
                if self._tokens >= weight:
                    self._tokens -= weight
                    return
                deficit = weight - self._tokens
                wait_sec = deficit / self.refill_rate

            await asyncio.sleep(min(wait_sec, 1.0))
