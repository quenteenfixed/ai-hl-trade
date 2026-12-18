from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from pydantic import BaseModel, ConfigDict

from backend.core.config import get_settings
from backend.core.models import MarketMeta, Order, Position


@dataclass
class AccountRiskState:
    """Live account risk snapshot evaluated by RiskGuardian."""

    equity_usd: float
    day_start_equity_usd: float
    positions: list[Position] = field(default_factory=list)
    consecutive_stops: int = 0


class RiskDecision(BaseModel):
    """Result of RiskGuardian.approve()."""

    model_config = ConfigDict(extra="ignore")

    approved: bool
    reason: str = "approved"


class RiskGuardian:
    """Independent Hard Risk Guardian (highest priority, cannot be bypassed).

    Enforces:
    1. Single-trade stop-loss requirement & max loss <= 1.5% equity
    2. Daily drawdown >= 5% or >= 5 consecutive stops -> 24h circuit breaker + cancel/close all
    3. Total leverage <= 3.0x and single-coin exposure <= 30% equity
    4. Spread > 0.30% or |mark - oracle|/oracle > 2.0% -> reject opening orders
    5. WS heartbeat timeout >= 30s -> cancel all open orders
    6. Emergency /kill support
    """

    def __init__(
        self,
        max_single_loss_pct: float | None = None,
        daily_drawdown_pct: float | None = None,
        max_consecutive_stops: int | None = None,
        max_leverage: float | None = None,
        max_coin_exposure_pct: float | None = None,
        max_spread_pct: float | None = None,
        max_basis_pct: float | None = None,
        ws_timeout_sec: int | None = None,
        on_cancel_all: Callable[[], Awaitable[Any]] | None = None,
        on_close_all: Callable[[], Awaitable[Any]] | None = None,
        on_pause_all: Callable[[], Awaitable[Any]] | None = None,
        on_alert: Callable[[str, str, str], Awaitable[Any]] | None = None,
    ) -> None:
        s = get_settings()
        self.max_single_loss_pct = (
            max_single_loss_pct if max_single_loss_pct is not None else s.risk_max_single_loss_pct
        )
        self.daily_drawdown_pct = (
            daily_drawdown_pct if daily_drawdown_pct is not None else s.risk_daily_drawdown_pct
        )
        self.max_consecutive_stops = (
            max_consecutive_stops
            if max_consecutive_stops is not None
            else s.risk_max_consecutive_stops
        )
        self.max_leverage = max_leverage if max_leverage is not None else s.risk_max_leverage
        self.max_coin_exposure_pct = (
            max_coin_exposure_pct
            if max_coin_exposure_pct is not None
            else s.risk_max_coin_exposure_pct
        )
        self.max_spread_pct = max_spread_pct if max_spread_pct is not None else s.risk_max_spread_pct
        self.max_basis_pct = max_basis_pct if max_basis_pct is not None else s.risk_max_basis_pct
        self.ws_timeout_sec = ws_timeout_sec if ws_timeout_sec is not None else s.risk_ws_timeout_sec

        self.on_cancel_all = on_cancel_all
        self.on_close_all = on_close_all
        self.on_pause_all = on_pause_all
        self.on_alert = on_alert

        self.circuit_breaker_until_ms: int = 0
        self.circuit_breaker_reason: str = ""
        self.killed: bool = False
        self.ws_watchdog_tripped: bool = False

    def is_locked(self, now_ms: int | None = None) -> bool:
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        return self.killed or ts < self.circuit_breaker_until_ms

    def reset_lock(self) -> None:
        """Manual operator reset after reviewing circuit breaker."""
        self.killed = False
        self.circuit_breaker_until_ms = 0
        self.circuit_breaker_reason = ""
        self.ws_watchdog_tripped = False

    def approve(
        self,
        order: Order,
        account: AccountRiskState,
        market: MarketMeta | None = None,
        l2_book: dict[str, Any] | None = None,
        now_ms: int | None = None,
    ) -> RiskDecision:
        """Validate an order before sending to broker/exchange."""
        ts = now_ms if now_ms is not None else int(time.time() * 1000)

        # Reduce-only / risk-reducing orders are always permitted
        if order.reduce_only:
            return RiskDecision(approved=True, reason="reduce_only_permitted")

        if self.is_locked(ts):
            return RiskDecision(
                approved=False,
                reason=f"circuit_breaker_active:{self.circuit_breaker_reason or 'locked'}",
            )

        equity = account.equity_usd
        if equity <= 0:
            return RiskDecision(approved=False, reason="zero_or_negative_equity")

        est_px = order.limit_px or (market.mark_px if market else 0.0)
        if est_px <= 0:
            return RiskDecision(approved=False, reason="invalid_order_price")

        order_notional = order.size * est_px

        # 1. Single-trade risk cap (directional perp/hip3 entries require stop_loss_px)
        if order.market_type in ("perp", "hip3"):
            if order.stop_loss_px is None or order.stop_loss_px <= 0:
                return RiskDecision(approved=False, reason="missing_stop_loss_px")
            potential_loss = order.size * abs(est_px - order.stop_loss_px)
            if potential_loss > equity * self.max_single_loss_pct:
                return RiskDecision(
                    approved=False,
                    reason=(
                        f"single_trade_risk_exceeded:{potential_loss:.2f}"
                        f">{equity * self.max_single_loss_pct:.2f}"
                    ),
                )

        # 2. Leverage & single-coin concentration
        total_notional = sum(
            abs(p.notional_usd) if p.notional_usd else abs(p.size * p.mark_px)
            for p in account.positions
        )
        if (total_notional + order_notional) / equity > self.max_leverage:
            return RiskDecision(
                approved=False,
                reason=f"max_leverage_exceeded:limit={self.max_leverage}x",
            )

        coin_notional = sum(
            (abs(p.notional_usd) if p.notional_usd else abs(p.size * p.mark_px))
            for p in account.positions
            if p.coin == order.coin
        )
        if (coin_notional + order_notional) / equity > self.max_coin_exposure_pct:
            return RiskDecision(
                approved=False,
                reason=f"coin_concentration_exceeded:{order.coin}",
            )

        # 3. Abnormal basis check (|mark - oracle| / oracle > 2.0%)
        if market is not None and market.oracle_px > 0 and market.mark_px > 0:
            basis = abs(market.mark_px - market.oracle_px) / market.oracle_px
            if basis > self.max_basis_pct:
                return RiskDecision(
                    approved=False,
                    reason=f"abnormal_basis:{basis:.4%}>{self.max_basis_pct:.2%}",
                )

        # 4. Abnormal bid-ask spread check (> 0.30%)
        if l2_book is not None:
            levels = l2_book.get("levels", [])
            if isinstance(levels, list) and len(levels) >= 2 and levels[0] and levels[1]:
                best_bid = float(
                    levels[0][0]["px"] if isinstance(levels[0][0], dict) else levels[0][0][0]
                )
                best_ask = float(
                    levels[1][0]["px"] if isinstance(levels[1][0], dict) else levels[1][0][0]
                )
                mid = (best_bid + best_ask) / 2.0
                if mid > 0:
                    spread_pct = (best_ask - best_bid) / mid
                    if spread_pct > self.max_spread_pct:
                        return RiskDecision(
                            approved=False,
                            reason=f"abnormal_spread:{spread_pct:.4%}>{self.max_spread_pct:.2%}",
                        )

        return RiskDecision(approved=True, reason="approved")

    async def inspect_account(
        self,
        account: AccountRiskState,
        ws_last_message_ms: int,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        """Periodic 3s patrol: checks daily drawdown, consecutive stops, and WS watchdog."""
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        actions: list[str] = []

        # 1. Daily drawdown or consecutive stops -> 24h global circuit breaker
        dd_pct = 0.0
        if account.day_start_equity_usd > 0:
            dd_pct = max(
                0.0,
                (account.day_start_equity_usd - account.equity_usd) / account.day_start_equity_usd,
            )

        if not self.is_locked(ts) and (
            dd_pct >= self.daily_drawdown_pct
            or account.consecutive_stops >= self.max_consecutive_stops
        ):
            reason = (
                f"daily_drawdown_{dd_pct:.2%}"
                if dd_pct >= self.daily_drawdown_pct
                else f"consecutive_stops_{account.consecutive_stops}"
            )
            self.circuit_breaker_until_ms = ts + 24 * 3600 * 1000
            self.circuit_breaker_reason = reason
            actions.append(f"circuit_breaker:{reason}")

            if self.on_cancel_all:
                await self.on_cancel_all()
                actions.append("cancelled_all_orders")
            if self.on_close_all:
                await self.on_close_all()
                actions.append("closed_all_directional")
            if self.on_pause_all:
                await self.on_pause_all()
                actions.append("paused_all_strategies")
            if self.on_alert:
                await self.on_alert(
                    "CRITICAL",
                    "Global Circuit Breaker Triggered",
                    f"Reason: {reason}. Locked for 24h; all orders cancelled and positions closed.",
                )

        # 2. WS heartbeat watchdog (30s timeout -> cancel open orders)
        if ws_last_message_ms > 0 and (ts - ws_last_message_ms) >= self.ws_timeout_sec * 1000:
            if not self.ws_watchdog_tripped:
                self.ws_watchdog_tripped = True
                actions.append("ws_watchdog_cancel_all")
                if self.on_cancel_all:
                    await self.on_cancel_all()
                if self.on_alert:
                    await self.on_alert(
                        "WARNING",
                        "WebSocket Heartbeat Timeout",
                        f"No WS message for >= {self.ws_timeout_sec}s. Cancelled open resting orders.",
                    )
        else:
            self.ws_watchdog_tripped = False

        return {
            "locked": self.is_locked(ts),
            "circuit_breaker_reason": self.circuit_breaker_reason,
            "daily_drawdown_pct": dd_pct,
            "ws_watchdog_tripped": self.ws_watchdog_tripped,
            "actions": actions,
        }

    async def trigger_emergency_kill(self, reason: str = "manual_kill") -> dict[str, Any]:
        """Emergency kill switch: cancel all, close all, pause all strategies, lock."""
        self.killed = True
        self.circuit_breaker_reason = reason
        if self.on_cancel_all:
            await self.on_cancel_all()
        if self.on_close_all:
            await self.on_close_all()
        if self.on_pause_all:
            await self.on_pause_all()
        if self.on_alert:
            await self.on_alert(
                "CRITICAL",
                "Emergency Kill Activated",
                f"Reason: {reason}. All orders cancelled, positions closed, strategies paused.",
            )
        return {"killed": True, "reason": reason}
