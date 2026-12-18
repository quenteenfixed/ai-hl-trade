from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Literal

from backend.core.models import Signal
from backend.strategies.base import BaseStrategy, StrategyContext


@dataclass
class SmartMoneyCandidate:
    """Evaluated trader metrics used for Smart Money pool admission."""

    address: str
    completed_trades_count: int
    median_holding_duration_ms: int
    profit_factor: float
    win_rate: float  # [0.0, 1.0]
    calmar_ratio: float
    abnormal_inflow_holding: bool = False
    is_spot_perp_hedger: bool = False


@dataclass
class TraderOpenEvent:
    """Observed smart-money position open/close event."""

    address: str
    coin: str
    direction: Literal["long", "short", "close"]
    ts_ms: int
    dex: str = ""


class SmartMoneyConsensusStrategy(BaseStrategy):
    """Strategy S1: Multi-factor Smart Money Consensus following."""

    def __init__(
        self,
        mode: Literal["off", "paper", "live"] = "off",
        allocated_capital_usd: float = 2_500.0,
        params: dict[str, Any] | None = None,
    ) -> None:
        defaults: dict[str, Any] = {
            "min_completed_trades": 20,
            "min_median_hold_ms": 2 * 3600 * 1000,
            "min_profit_factor": 1.6,
            "min_win_rate": 0.45,
            "min_calmar_ratio": 1.5,
            "consensus_k": 3,
            "consensus_window_ms": 60 * 60 * 1000,
            "max_crowd_ratio": 4.0,
            "stop_loss_pct": 0.03,
            "take_profit_pct": 0.06,
            "trailing_stop_pct": 0.025,
            "max_positions": 4,
            "exit_consensus_ratio": 0.50,
        }
        if params:
            defaults.update(params)
        super().__init__(
            strategy_id="s1_smart_money",
            mode=mode,
            allocated_capital_usd=allocated_capital_usd,
            params=defaults,
        )
        self.qualified_pool: set[str] = set()
        self.recent_events: list[TraderOpenEvent] = []
        self.initiators_by_coin: dict[str, set[str]] = {}
        self.peak_price_by_coin: dict[str, float] = {}

    def refresh_pool(self, candidates: list[SmartMoneyCandidate]) -> set[str]:
        """Filter smart money pool using strict quality & anti-gaming rules."""
        p = self.params
        pool: set[str] = set()
        for c in candidates:
            if c.completed_trades_count < int(p["min_completed_trades"]):
                continue
            if c.median_holding_duration_ms < int(p["min_median_hold_ms"]):
                continue
            if c.profit_factor < float(p["min_profit_factor"]):
                continue
            if c.win_rate < float(p["min_win_rate"]):
                continue
            if c.calmar_ratio < float(p["min_calmar_ratio"]):
                continue
            if c.abnormal_inflow_holding or c.is_spot_perp_hedger:
                continue
            pool.add(c.address.lower())
        self.qualified_pool = pool
        return pool

    def record_trader_event(self, ev: TraderOpenEvent) -> None:
        addr = ev.address.lower()
        if addr not in self.qualified_pool:
            return
        self.recent_events.append(
            TraderOpenEvent(
                address=addr,
                coin=ev.coin,
                direction=ev.direction,
                ts_ms=ev.ts_ms,
                dex=ev.dex,
            )
        )

    async def on_tick(self, ctx: StrategyContext) -> list[Signal]:
        if not self.is_active:
            return []

        window_ms = int(self.params["consensus_window_ms"])
        cutoff = ctx.now_ms - window_ms
        # Prune stale events to avoid unbounded memory growth
        self.recent_events = [e for e in self.recent_events if e.ts_ms >= cutoff]

        signals: list[Signal] = []

        # 1. Check exits for open positions (consensus exit or trailing/fixed SL/TP)
        for coin, pos in list(ctx.open_positions.items()):
            mkt = ctx.markets.get(coin)
            cur_px = mkt.mark_px if mkt and mkt.mark_px > 0 else pos.mark_px
            if cur_px <= 0:
                continue

            initiators = self.initiators_by_coin.get(coin, set())
            closed_count = sum(
                1
                for e in self.recent_events
                if e.coin == coin and e.direction == "close" and e.address in initiators
            )
            consensus_exit = bool(initiators) and (
                closed_count / len(initiators) >= float(self.params["exit_consensus_ratio"])
            )

            # Trailing stop tracking
            prev_peak = self.peak_price_by_coin.get(coin, pos.entry_px)
            if pos.side == "long":
                peak = max(prev_peak, cur_px)
                self.peak_price_by_coin[coin] = peak
                pnl_pct = (cur_px - pos.entry_px) / pos.entry_px if pos.entry_px > 0 else 0.0
                trail_hit = (peak - cur_px) / peak >= float(self.params["trailing_stop_pct"])
            else:
                peak = min(prev_peak, cur_px)
                self.peak_price_by_coin[coin] = peak
                pnl_pct = (pos.entry_px - cur_px) / pos.entry_px if pos.entry_px > 0 else 0.0
                trail_hit = (cur_px - peak) / peak >= float(self.params["trailing_stop_pct"])

            sl_hit = pnl_pct <= -float(self.params["stop_loss_pct"])
            tp_hit = pnl_pct >= float(self.params["take_profit_pct"])

            if consensus_exit or sl_hit or tp_hit or trail_hit:
                reason = (
                    "consensus_exit"
                    if consensus_exit
                    else ("stop_loss" if sl_hit else ("take_profit" if tp_hit else "trailing_stop"))
                )
                signals.append(
                    Signal(
                        signal_id=f"s1-exit-{coin}-{uuid.uuid4().hex[:6]}",
                        strategy_id=self.strategy_id,
                        coin=coin,
                        dex=pos.dex,
                        market_type="hip3" if pos.dex else "perp",
                        direction="close",
                        expected_px=cur_px,
                        reason=reason,
                        created_at_ms=ctx.now_ms,
                    )
                )

        # 2. Check new consensus entries
        k = int(self.params["consensus_k"])
        max_crowd = float(self.params["max_crowd_ratio"])
        max_pos = int(self.params["max_positions"])
        per_trade_notional = self.allocated_capital_usd / max(1, max_pos)

        coins_seen = {e.coin for e in self.recent_events if e.direction in ("long", "short")}
        for coin in sorted(coins_seen):
            if coin in ctx.open_positions or len(ctx.open_positions) >= max_pos:
                continue
            mkt = ctx.markets.get(coin)
            if mkt is None or mkt.mark_px <= 0:
                continue

            long_addrs = {
                e.address for e in self.recent_events if e.coin == coin and e.direction == "long"
            }
            short_addrs = {
                e.address for e in self.recent_events if e.coin == coin and e.direction == "short"
            }

            direction: Literal["long", "short"] | None = None
            initiators: set[str] = set()
            if len(long_addrs) >= k and len(long_addrs) > len(short_addrs):
                if ctx.whale_long_short_ratio <= max_crowd:
                    direction = "long"
                    initiators = long_addrs
            elif len(short_addrs) >= k and len(short_addrs) > len(long_addrs):
                if ctx.whale_long_short_ratio >= (1.0 / max_crowd):
                    direction = "short"
                    initiators = short_addrs

            if direction is None:
                continue

            sl_pct = float(self.params["stop_loss_pct"])
            tp_pct = float(self.params["take_profit_pct"])
            sl_px = mkt.mark_px * (1.0 - sl_pct) if direction == "long" else mkt.mark_px * (1.0 + sl_pct)
            tp_px = mkt.mark_px * (1.0 + tp_pct) if direction == "long" else mkt.mark_px * (1.0 - tp_pct)

            self.initiators_by_coin[coin] = initiators
            self.peak_price_by_coin[coin] = mkt.mark_px
            signals.append(
                Signal(
                    signal_id=f"s1-entry-{coin}-{uuid.uuid4().hex[:6]}",
                    strategy_id=self.strategy_id,
                    coin=coin,
                    dex=mkt.dex,
                    market_type=mkt.market_type,
                    direction=direction,
                    confidence=min(1.0, len(initiators) / max(1, k)),
                    target_notional_usd=per_trade_notional,
                    expected_px=mkt.mark_px,
                    stop_loss_px=sl_px,
                    take_profit_px=tp_px,
                    reason=f"smart_money_consensus_{len(initiators)}_traders",
                    created_at_ms=ctx.now_ms,
                )
            )

        return signals
