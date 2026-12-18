from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Literal

from backend.core.models import (
    LiquidationEvent,
    MarketMeta,
    Position,
    PredictionMarket,
    Signal,
    SpotPairInfo,
)


@dataclass
class StrategyContext:
    """Shared market and state snapshot passed to strategies on each event/tick."""

    now_ms: int
    markets: dict[str, MarketMeta] = field(default_factory=dict)
    spot_pairs: dict[str, SpotPairInfo] = field(default_factory=dict)
    l2_books: dict[str, dict[str, Any]] = field(default_factory=dict)
    open_positions: dict[str, Position] = field(default_factory=dict)
    whale_long_short_ratio: float = 1.0
    prediction_markets: list[PredictionMarket] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)


class BaseStrategy(ABC):
    """Abstract base class for all quantitative strategies (S1-S4)."""

    def __init__(
        self,
        strategy_id: str,
        mode: Literal["off", "paper", "live"] = "off",
        allocated_capital_usd: float = 2_500.0,
        params: dict[str, Any] | None = None,
    ) -> None:
        self.strategy_id = strategy_id
        self.mode: Literal["off", "paper", "live"] = mode
        self.allocated_capital_usd = float(allocated_capital_usd)
        self.params: dict[str, Any] = dict(params or {})

    @property
    def is_active(self) -> bool:
        return self.mode != "off"

    def set_mode(self, mode: Literal["off", "paper", "live"]) -> None:
        self.mode = mode

    def update_params(self, new_params: dict[str, Any]) -> None:
        """Hot-reload strategy parameters."""
        self.params.update(new_params)

    @abstractmethod
    async def on_tick(self, ctx: StrategyContext) -> list[Signal]:
        """Called periodically (e.g. every 5-60s) with latest market snapshot."""

    async def on_trade(self, trade: dict[str, Any], ctx: StrategyContext) -> list[Signal]:
        """Optional hook called on real-time trade events."""
        return []

    async def on_liquidation(
        self, liq: LiquidationEvent, ctx: StrategyContext
    ) -> list[Signal]:
        """Optional hook called on real-time liquidation events."""
        return []
