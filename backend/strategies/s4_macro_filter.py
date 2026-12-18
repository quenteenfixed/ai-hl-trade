from __future__ import annotations

from typing import Any, Literal

from backend.core.models import Signal
from backend.strategies.base import BaseStrategy, StrategyContext


class MacroRegimeFilter(BaseStrategy):
    """Strategy S4: Polymarket / Kalshi Macro Event Risk Filter Gate.

    Applies a sizing multiplier (default 0.5x or 0.0x) to new directional entries
    from S1/S2 when a monitored prediction market moves >= 10% in 1h or when
    within 30 minutes of a scheduled macro release window.
    Exits (`direction == "close"`) are NEVER throttled.
    """

    def __init__(
        self,
        mode: Literal["off", "paper", "live"] = "paper",
        params: dict[str, Any] | None = None,
    ) -> None:
        defaults: dict[str, Any] = {
            "monitored_market_ids": [],
            "prob_shock_threshold_1h": 0.10,
            "macro_window_pre_ms": 30 * 60 * 1000,
            "shock_size_multiplier": 0.5,
            "pause_on_macro_shock": False,
            "scheduled_event_times_ms": [],
        }
        if params:
            defaults.update(params)
        super().__init__(
            strategy_id="s4_macro_filter",
            mode=mode,
            allocated_capital_usd=0.0,
            params=defaults,
        )

    async def on_tick(self, ctx: StrategyContext) -> list[Signal]:
        return []

    def get_directional_multiplier(self, ctx: StrategyContext) -> tuple[float, str]:
        """Return `(multiplier, reason)` for new directional entries."""
        if not self.is_active:
            return 1.0, "filter_off"

        # 1. Check scheduled macro release window (30 min before event)
        pre_ms = int(self.params["macro_window_pre_ms"])
        for ev_ts in self.params.get("scheduled_event_times_ms", []):
            if 0 <= (int(ev_ts) - ctx.now_ms) <= pre_ms:
                mult = 0.0 if self.params["pause_on_macro_shock"] else float(
                    self.params["shock_size_multiplier"]
                )
                return mult, "scheduled_macro_window"

        # 2. Check Polymarket / Kalshi 1h implied probability shock >= 10%
        monitored = set(self.params.get("monitored_market_ids", []))
        shock_thresh = float(self.params["prob_shock_threshold_1h"])
        for pm in ctx.prediction_markets:
            if monitored and pm.market_id not in monitored:
                continue
            if abs(pm.delta_prob_1h) >= shock_thresh:
                mult = 0.0 if self.params["pause_on_macro_shock"] else float(
                    self.params["shock_size_multiplier"]
                )
                return mult, f"pred_market_shock:{pm.market_id}:{pm.delta_prob_1h:+.2%}"

        return 1.0, "normal"

    def filter_signals(self, signals: list[Signal], ctx: StrategyContext) -> list[Signal]:
        """Apply macro regime scaling to directional entry signals; preserve closes unchanged."""
        mult, reason = self.get_directional_multiplier(ctx)
        if mult >= 1.0:
            return signals

        filtered: list[Signal] = []
        for s in signals:
            if s.direction == "close":
                filtered.append(s)
                continue
            if mult <= 0.0:
                continue
            filtered.append(
                s.model_copy(
                    update={
                        "target_notional_usd": s.target_notional_usd * mult,
                        "reason": f"{s.reason}|{reason}",
                    }
                )
            )
        return filtered
