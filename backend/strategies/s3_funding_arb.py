from __future__ import annotations

import uuid
from collections import defaultdict, deque
from typing import Any, Literal

from backend.core.models import Signal
from backend.strategies.base import BaseStrategy, StrategyContext


class FundingArbStrategy(BaseStrategy):
    """Strategy S3: 1h Funding Rate Delta-Neutral Spot-Perp Arb & HIP-3 Basis Monitor."""

    def __init__(
        self,
        mode: Literal["off", "paper", "live"] = "off",
        allocated_capital_usd: float = 4_000.0,
        params: dict[str, Any] | None = None,
    ) -> None:
        defaults: dict[str, Any] = {
            "entry_annualized_funding": 0.30,  # > 30% APR over 6h avg
            "exit_annualized_funding": 0.05,  # < 5% APR for 3h consecutively
            "funding_lookback_hours": 6,
            "exit_confirm_hours": 3,
            "roundtrip_fee_rate": 0.0014,  # ~14 bps total (Spot + Perp open & close)
            "max_payback_hours": 24.0,
            "hip3_basis_alert_pct": 0.005,  # 50 bps basis deviation on HIP-3
            "arb_leg_notional_usd": 1_000.0,
        }
        if params:
            defaults.update(params)
        super().__init__(
            strategy_id="s3_funding_arb",
            mode=mode,
            allocated_capital_usd=allocated_capital_usd,
            params=defaults,
        )
        self._funding_history: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=24))
        self._low_funding_streak: dict[str, int] = defaultdict(int)
        self.active_arb_coins: set[str] = set()
        self.hip3_alerts: list[dict[str, Any]] = []

    def record_hourly_funding(self, coin: str, annualized_funding: float) -> None:
        self._funding_history[coin].append(annualized_funding)

    async def on_tick(self, ctx: StrategyContext) -> list[Signal]:
        if not self.is_active:
            return []

        signals: list[Signal] = []
        self.hip3_alerts.clear()

        # 1. Monitor HIP-3 basis (MarkPx vs OraclePx)
        hip3_thresh = float(self.params["hip3_basis_alert_pct"])
        for coin, mkt in ctx.markets.items():
            if mkt.market_type == "hip3" and abs(mkt.basis_rate) >= hip3_thresh:
                self.hip3_alerts.append(
                    {
                        "coin": coin,
                        "basis_rate": mkt.basis_rate,
                        "mark_px": mkt.mark_px,
                        "oracle_px": mkt.oracle_px,
                        "ts_ms": ctx.now_ms,
                    }
                )

        # 2. Check Spot-Perp Funding Arb entries & exits
        lookback = int(self.params["funding_lookback_hours"])
        entry_apr = float(self.params["entry_annualized_funding"])
        exit_apr = float(self.params["exit_annualized_funding"])
        exit_hours = int(self.params["exit_confirm_hours"])
        roundtrip_fee = float(self.params["roundtrip_fee_rate"])
        max_payback_h = float(self.params["max_payback_hours"])
        leg_ntl = float(self.params["arb_leg_notional_usd"])

        # Find coins that have both a Perp market and a Spot pair (e.g. HYPE & HYPE/USDC)
        spot_by_base = {
            sp.base_token: sp for sp in ctx.spot_pairs.values() if sp.quote_token == "USDC"
        }

        for coin, mkt in ctx.markets.items():
            if mkt.market_type != "perp" or coin not in spot_by_base:
                continue
            spot_pair = spot_by_base[coin]
            if mkt.mark_px <= 0 or spot_pair.mark_px <= 0:
                continue

            hist = list(self._funding_history[coin])
            if not hist:
                continue
            avg_apr = sum(hist[-lookback:]) / min(len(hist), lookback)
            latest_apr = hist[-1]

            # Exit check for active arbs
            if coin in self.active_arb_coins:
                if latest_apr < 0:
                    self._low_funding_streak[coin] = exit_hours
                elif latest_apr < exit_apr:
                    self._low_funding_streak[coin] += 1
                else:
                    self._low_funding_streak[coin] = 0

                if self._low_funding_streak[coin] >= exit_hours:
                    self.active_arb_coins.discard(coin)
                    self._low_funding_streak[coin] = 0
                    signals.extend(
                        [
                            Signal(
                                signal_id=f"s3-close-spot-{coin}-{uuid.uuid4().hex[:6]}",
                                strategy_id=self.strategy_id,
                                coin=spot_pair.pair_name,
                                dex="spot",
                                market_type="spot",
                                direction="close",
                                expected_px=spot_pair.mark_px,
                                reason="funding_arb_exit",
                                created_at_ms=ctx.now_ms,
                            ),
                            Signal(
                                signal_id=f"s3-close-perp-{coin}-{uuid.uuid4().hex[:6]}",
                                strategy_id=self.strategy_id,
                                coin=coin,
                                dex="",
                                market_type="perp",
                                direction="close",
                                expected_px=mkt.mark_px,
                                reason="funding_arb_exit",
                                created_at_ms=ctx.now_ms,
                            ),
                        ]
                    )
                continue

            # Entry check: 6h avg APR > 30% AND payback < 24h
            if avg_apr > entry_apr:
                hourly_rate = avg_apr / (24.0 * 365.0)
                payback_hours = (roundtrip_fee / hourly_rate) if hourly_rate > 0 else float("inf")
                if payback_hours < max_payback_h:
                    self.active_arb_coins.add(coin)
                    self._low_funding_streak[coin] = 0
                    signals.extend(
                        [
                            Signal(
                                signal_id=f"s3-open-spot-{coin}-{uuid.uuid4().hex[:6]}",
                                strategy_id=self.strategy_id,
                                coin=spot_pair.pair_name,
                                dex="spot",
                                market_type="spot",
                                direction="long",
                                target_notional_usd=leg_ntl,
                                expected_px=spot_pair.mark_px,
                                reason=f"funding_arb_spot_buy_apr={avg_apr:.2%}",
                                created_at_ms=ctx.now_ms,
                            ),
                            Signal(
                                signal_id=f"s3-open-perp-{coin}-{uuid.uuid4().hex[:6]}",
                                strategy_id=self.strategy_id,
                                coin=coin,
                                dex="",
                                market_type="perp",
                                direction="short",
                                target_notional_usd=leg_ntl,
                                expected_px=mkt.mark_px,
                                reason=f"funding_arb_perp_short_apr={avg_apr:.2%}",
                                created_at_ms=ctx.now_ms,
                            ),
                        ]
                    )

        return signals
