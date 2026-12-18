from __future__ import annotations

import asyncio
import pytest

from backend.core.rate_limiter import RateLimitDegradedError, WeightRateLimiter


@pytest.mark.asyncio
async def test_rate_limiter_degrades_low_priority_above_80_pct() -> None:
    limiter = WeightRateLimiter(max_weight=100, window_seconds=60.0, degrade_ratio=0.80)

    # Consume 85% of budget (85 / 100) so sub-ms refill doesn't drop below 80%
    assert await limiter.try_acquire(85, priority="normal") is True
    assert limiter.is_degraded is True

    # Low-priority requests must be shed
    assert await limiter.try_acquire(1, priority="low") is False
    with pytest.raises(RateLimitDegradedError):
        await limiter.acquire(1, priority="low")

    # Critical and normal requests still succeed while tokens remain
    assert await limiter.try_acquire(10, priority="critical") is True
    await limiter.acquire(5, priority="normal")


@pytest.mark.asyncio
async def test_rate_limiter_refills_tokens() -> None:
    limiter = WeightRateLimiter(max_weight=100, window_seconds=1.0, degrade_ratio=0.80)
    assert await limiter.try_acquire(100, priority="critical") is True
    assert await limiter.try_acquire(10, priority="normal") is False

    await asyncio.sleep(0.25)
    assert await limiter.try_acquire(10, priority="normal") is True
