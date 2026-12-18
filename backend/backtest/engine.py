from __future__ import annotations

import math
from typing import Any

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from backend.core.models import CompletedTrade, FillRecord, FundingRecord
from backend.data.analytics import reconstruct_completed_trades


class BacktestConfig(BaseModel):
    """Configuration for historical replay & friction stress testing."""

    model_config = ConfigDict(extra="ignore")

    initial_capital_usd: float = 10_000.0
    slippage_pct: float = 0.0005  # 5 bps per side (10 bps round-trip)
    taker_fee_rate: float = 0.00035
    maker_fee_rate: float = 0.0001
    override_fees_with_taker: bool = False
    use_funding: bool = True
    aggregate_oid: bool = True
    exclude_top_outliers: int = 2


class BacktestReport(BaseModel):
    """Comprehensive backtest & friction stress-test report."""

    model_config = ConfigDict(extra="ignore")

    initial_capital_usd: float
    final_equity_usd: float
    net_pnl_usd: float
    roi_pct: float
    ideal_net_pnl_usd: float
    ideal_roi_pct: float
    slippage_drag_usd: float
    outlier_trimmed_pnl_usd: float
    outlier_trimmed_roi_pct: float
    total_trades: int
    winning_trades: int
    losing_trades: int
    win_rate_pct: float
    profit_factor: float
    max_drawdown_usd: float
    max_drawdown_pct: float
    sharpe_ratio: float
    calmar_ratio: float
    equity_curve: list[dict[str, float | int]] = Field(default_factory=list)
    trades: list[CompletedTrade] = Field(default_factory=list)


class BacktestEngine:
    """Historical backtest engine with oid aggregation, reverse-split, and friction stress-testing."""

    def __init__(self, config: BacktestConfig | None = None) -> None:
        self.config = config or BacktestConfig()

    def run_trader_replay(
        self,
        address: str,
        fills: list[FillRecord],
        funding_records: list[FundingRecord] | None = None,
    ) -> BacktestReport:
        """Replay a trader's historical fills with slippage, fee, and outlier stress testing."""
        funding = funding_records if self.config.use_funding else []
        raw_trades = reconstruct_completed_trades(
            address=address,
            fills=fills,
            funding_records=funding,
            aggregate_oid=self.config.aggregate_oid,
        )
        return self.evaluate_completed_trades(raw_trades)

    def evaluate_completed_trades(self, trades: list[CompletedTrade]) -> BacktestReport:
        """Apply friction stress-testing and compute risk/return metrics over CompletedTrades."""
        cfg = self.config
        ordered = sorted(trades, key=lambda t: t.close_time)

        if not ordered:
            return BacktestReport(
                initial_capital_usd=cfg.initial_capital_usd,
                final_equity_usd=cfg.initial_capital_usd,
                net_pnl_usd=0.0,
                roi_pct=0.0,
                ideal_net_pnl_usd=0.0,
                ideal_roi_pct=0.0,
                slippage_drag_usd=0.0,
                outlier_trimmed_pnl_usd=0.0,
                outlier_trimmed_roi_pct=0.0,
                total_trades=0,
                winning_trades=0,
                losing_trades=0,
                win_rate_pct=0.0,
                profit_factor=0.0,
                max_drawdown_usd=0.0,
                max_drawdown_pct=0.0,
                sharpe_ratio=0.0,
                calmar_ratio=0.0,
            )

        stressed_trades: list[CompletedTrade] = []
        ideal_pnls: list[float] = []
        stressed_pnls: list[float] = []

        equity = cfg.initial_capital_usd
        peak_equity = equity
        max_dd_usd = 0.0
        max_dd_pct = 0.0
        equity_curve: list[dict[str, float | int]] = [
            {"time": ordered[0].open_time, "equity": equity}
        ]

        for t in ordered:
            # Ideal zero-slippage PnL
            fee_ideal = (
                t.total_volume_usd * cfg.taker_fee_rate
                if cfg.override_fees_with_taker
                else t.total_fee
            )
            ideal_pnl = t.gross_pnl - fee_ideal + (t.funding_usd if cfg.use_funding else 0.0)
            ideal_pnls.append(ideal_pnl)

            # Friction-stressed PnL: slippage applied to total entry + exit volume
            slippage_cost = t.total_volume_usd * cfg.slippage_pct
            stressed_pnl = ideal_pnl - slippage_cost
            stressed_pnls.append(stressed_pnl)

            max_ntl = t.max_size * t.entry_px if t.entry_px > 0 else 0.0
            stressed_roi = (stressed_pnl / max_ntl * 100.0) if max_ntl > 0 else 0.0

            stressed_trades.append(
                t.model_copy(
                    update={
                        "total_fee": fee_ideal + slippage_cost,
                        "net_pnl": stressed_pnl,
                        "roi_pct": stressed_roi,
                    }
                )
            )

            equity += stressed_pnl
            peak_equity = max(peak_equity, equity)
            dd_usd = peak_equity - equity
            dd_pct = (dd_usd / peak_equity * 100.0) if peak_equity > 0 else 0.0
            max_dd_usd = max(max_dd_usd, dd_usd)
            max_dd_pct = max(max_dd_pct, dd_pct)
            equity_curve.append({"time": t.close_time, "equity": equity})

        net_pnl = sum(stressed_pnls)
        ideal_net_pnl = sum(ideal_pnls)
        slippage_drag = ideal_net_pnl - net_pnl

        wins = [p for p in stressed_pnls if p > 0]
        losses = [p for p in stressed_pnls if p < 0]
        gross_win = sum(wins)
        gross_loss = abs(sum(losses))
        profit_factor = (gross_win / gross_loss) if gross_loss > 0 else (float("inf") if gross_win > 0 else 0.0)
        win_rate_pct = (len(wins) / len(stressed_pnls) * 100.0) if stressed_pnls else 0.0

        # Outlier-trimmed PnL (exclude top K winning trades)
        k = max(0, cfg.exclude_top_outliers)
        sorted_desc = sorted(stressed_pnls, reverse=True)
        trimmed_pnls = sorted_desc[k:] if k < len(sorted_desc) else []
        outlier_trimmed_pnl = sum(trimmed_pnls)

        # Sharpe & Calmar (per-trade returns annualized roughly over span)
        returns = np.array(
            [p / cfg.initial_capital_usd for p in stressed_pnls], dtype=float
        )
        mean_r = float(np.mean(returns))
        std_r = float(np.std(returns, ddof=1)) if len(returns) > 1 else 0.0
        span_days = max(1.0, (ordered[-1].close_time - ordered[0].open_time) / 86_400_000.0)
        trades_per_year = len(ordered) * (365.0 / span_days)
        sharpe = ((mean_r / std_r) * math.sqrt(trades_per_year)) if std_r > 1e-12 else 0.0

        roi_pct = (net_pnl / cfg.initial_capital_usd * 100.0) if cfg.initial_capital_usd > 0 else 0.0
        annualized_roi_pct = roi_pct * (365.0 / span_days)
        calmar = (annualized_roi_pct / max_dd_pct) if max_dd_pct > 1e-9 else (
            float("inf") if annualized_roi_pct > 0 else 0.0
        )

        return BacktestReport(
            initial_capital_usd=cfg.initial_capital_usd,
            final_equity_usd=equity,
            net_pnl_usd=net_pnl,
            roi_pct=roi_pct,
            ideal_net_pnl_usd=ideal_net_pnl,
            ideal_roi_pct=(ideal_net_pnl / cfg.initial_capital_usd * 100.0)
            if cfg.initial_capital_usd > 0
            else 0.0,
            slippage_drag_usd=slippage_drag,
            outlier_trimmed_pnl_usd=outlier_trimmed_pnl,
            outlier_trimmed_roi_pct=(outlier_trimmed_pnl / cfg.initial_capital_usd * 100.0)
            if cfg.initial_capital_usd > 0
            else 0.0,
            total_trades=len(stressed_trades),
            winning_trades=len(wins),
            losing_trades=len(losses),
            win_rate_pct=win_rate_pct,
            profit_factor=profit_factor,
            max_drawdown_usd=max_dd_usd,
            max_drawdown_pct=max_dd_pct,
            sharpe_ratio=sharpe,
            calmar_ratio=calmar,
            equity_curve=equity_curve,
            trades=stressed_trades,
        )
