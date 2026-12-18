from __future__ import annotations

import uuid
from collections import defaultdict, deque
from typing import Any, Literal

import numpy as np

from backend.core.models import LiquidationEvent, Signal
from backend.strategies.base import BaseStrategy, StrategyContext


class LiquidationReversionStrategy(BaseStrategy):
    """Strategy S2: Liquidation Cascade Mean Reversion.

    Triggers counter-trend entries on liquid majors (BTC/ETH/SOL/HYPE) when:
    - 10m one-sided liquidation notional > mean + 3 * std
    - Open Interest drops simultaneously
    - L2 book depth recovers & 2m liquidation velocity decays
    - Hard stop-loss placed 0.6%~1.0% beyond extreme wick, max hold 4 hours.
    """

    def __init__(
        self,
        mode: Literal["off", "paper", "live"] = "off",
        allocated_capital_usd: float = 2_000.0,
        params: dict[str, Any] | None = None,
    ) -> None:
        defaults: dict[str, Any] = {
            "allowed_coins": ["BTC", "ETH", "SOL", "HYPE"],
            "window_ms": 10 * 60 * 1000,
            "recent_decay_ms": 2 * 60 * 1000,
            "z_score_threshold": 3.0,
            "wick_stop_buffer_pct": 0.008,  # 0.8% beyond extreme wick (within 0.6%~1.0%)
            "max_hold_ms": 4 * 3600 * 1000,
            "decay_ratio_max": 0.35,  # recent 2m rate < 35% of 10m peak rate
            "min_book_depth_usd": 50_000.0,
            "position_pct_of_capital": 0.25,
        }
        if params:
            defaults.update(params)
        super().__init__(
            strategy_id="s2_liq_reversion",
            mode=mode,
            allocated_capital_usd=allocated_capital_usd,
            params=defaults,
        )
        self._liq_events: dict[str, deque[LiquidationEvent]] = defaultdict(deque)
        self._baseline_10m_vols: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=144))
        self._prev_oi: dict[str, float] = {}
        self._entry_times: dict[str, int] = {}

    def record_baseline_volume(self, coin: str, vol_10m_usd: float) -> None:
        self._baseline_10m_vols[coin].append(vol_10m_usd)

    async def on_liquidation(
        self, liq: LiquidationEvent, ctx: StrategyContext
    ) -> list[Signal]:
        if liq.coin in self.params["allowed_coins"]:
            self._liq_events[liq.coin].append(liq)
        return []

    async def on_tick(self, ctx: StrategyContext) -> list[Signal]:
        if not self.is_active:
            return []

        signals: list[Signal] = []
        window_ms = int(self.params["window_ms"])
        recent_ms = int(self.params["recent_decay_ms"])
        max_hold_ms = int(self.params["max_hold_ms"])

        # 1. Check timeout / reversion to OraclePx exits
        for coin, pos in list(ctx.open_positions.items()):
            mkt = ctx.markets.get(coin)
            if mkt is None:
                continue
            opened_at = self._entry_times.get(coin, ctx.now_ms)
            timed_out = (ctx.now_ms - opened_at) >= max_hold_ms
            reverted = (
                (pos.side == "long" and mkt.mark_px >= mkt.oracle_px)
                or (pos.side == "short" and mkt.mark_px <= mkt.oracle_px)
            )
            if timed_out or reverted:
                signals.append(
                    Signal(
                        signal_id=f"s2-exit-{coin}-{uuid.uuid4().hex[:6]}",
                        strategy_id=self.strategy_id,
                        coin=coin,
                        dex=pos.dex,
                        market_type=mkt.market_type,
                        direction="close",
                        expected_px=mkt.mark_px,
                        reason="max_hold_timeout" if timed_out else "reverted_to_oracle",
                        created_at_ms=ctx.now_ms,
                    )
                )

        # 2. Scan allowed coins for cascade reversion entry
        for coin in self.params["allowed_coins"]:
            if coin in ctx.open_positions:
                continue
            mkt = ctx.markets.get(coin)
            if mkt is None or mkt.mark_px <= 0 or mkt.oracle_px <= 0:
                continue

            q = self._liq_events[coin]
            cutoff = ctx.now_ms - window_ms
            while q and q[0].time < cutoff:
                q.popleft()

            prev_oi = self._prev_oi.get(coin, mkt.open_interest)
            self._prev_oi[coin] = mkt.open_interest
            oi_dropped = mkt.open_interest < prev_oi

            if not q or not oi_dropped:
                continue

            long_liq_usd = sum(e.notional_usd for e in q if e.liq_side == "long")
            short_liq_usd = sum(e.notional_usd for e in q if e.liq_side == "short")
            dominant_side = "long" if long_liq_usd >= short_liq_usd else "short"
            dominant_vol = max(long_liq_usd, short_liq_usd)

            hist = list(self._baseline_10m_vols[coin])
            if len(hist) < 5:
                continue
            mean_v = float(np.mean(hist))
            std_v = float(np.std(hist, ddof=1))
            if std_v <= 0 or dominant_vol <= mean_v + float(self.params["z_score_threshold"]) * std_v:
                continue

            # Check liquidation velocity decay in recent 2m
            recent_cutoff = ctx.now_ms - recent_ms
            recent_vol = sum(
                e.notional_usd for e in q if e.liq_side == dominant_side and e.time >= recent_cutoff
            )
            early_vol = max(1e-9, dominant_vol - recent_vol)
            recent_rate = recent_vol / (recent_ms / 60_000.0)
            early_rate = early_vol / max(1.0, (window_ms - recent_ms) / 60_000.0)
            if recent_rate > early_rate * float(self.params["decay_ratio_max"]):
                continue

            # Check L2 book depth recovery
            book = ctx.l2_books.get(coin, {})
            levels = book.get("levels", [])
            if not levels or len(levels) < 2:
                continue
            top_bid_ntl = sum(
                float(l["px"]) * float(l["sz"]) if isinstance(l, dict) else float(l[0]) * float(l[1])
                for l in levels[0][:5]
            )
            top_ask_ntl = sum(
                float(l["px"]) * float(l["sz"]) if isinstance(l, dict) else float(l[0]) * float(l[1])
                for l in levels[1][:5]
            )
            if min(top_bid_ntl, top_ask_ntl) < float(self.params["min_book_depth_usd"]):
                continue

            # Counter-trend: long liquidations -> price crashed -> go LONG; short liqs -> go SHORT
            direction: Literal["long", "short"] = "long" if dominant_side == "long" else "short"
            wick_prices = [e.px for e in q if e.liq_side == dominant_side and e.px > 0]
            if not wick_prices:
                continue
            buf = float(self.params["wick_stop_buffer_pct"])
            if direction == "long":
                extreme_wick = min(wick_prices)
                stop_loss_px = extreme_wick * (1.0 - buf)
            else:
                extreme_wick = max(wick_prices)
                stop_loss_px = extreme_wick * (1.0 + buf)

            notional = self.allocated_capital_usd * float(self.params["position_pct_of_capital"])
            self._entry_times[coin] = ctx.now_ms
            signals.append(
                Signal(
                    signal_id=f"s2-rev-{coin}-{uuid.uuid4().hex[:6]}",
                    strategy_id=self.strategy_id,
                    coin=coin,
                    dex=mkt.dex,
                    market_type=mkt.market_type,
                    direction=direction,
                    target_notional_usd=notional,
                    expected_px=mkt.mark_px,
                    stop_loss_px=stop_loss_px,
                    take_profit_px=mkt.oracle_px,
                    reason=f"liq_cascade_{dominant_side}_z>{self.params['z_score_threshold']}",
                    created_at_ms=ctx.now_ms,
                )
            )

        return signals
