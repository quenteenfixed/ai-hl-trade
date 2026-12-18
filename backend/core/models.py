from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class MarketMeta(BaseModel):
    """Normalized market metadata and context across Main Perp, HIP-3, and Spot."""

    model_config = ConfigDict(extra="ignore")

    coin: str
    dex: str = ""
    market_type: Literal["perp", "hip3", "spot"] = "perp"
    sz_decimals: int = 4
    mark_px: float = 0.0
    oracle_px: float = 0.0
    mid_px: float = 0.0
    funding_rate_1h: float = 0.0
    funding_annualized: float = 0.0
    open_interest: float = 0.0
    open_interest_usd: float = 0.0
    volume_24h: float = 0.0
    basis_rate: float = 0.0
    updated_at_ms: int = 0


class SpotPairInfo(BaseModel):
    """Resolved Spot trading pair mapping raw `@index` identifiers to readable names."""

    model_config = ConfigDict(extra="ignore")

    token_index: int
    raw_name: str
    pair_name: str
    base_token: str
    quote_token: str = "USDC"
    mark_px: float = 0.0


class Position(BaseModel):
    """Normalized open position across Main Perp or HIP-3 DEX."""

    model_config = ConfigDict(extra="ignore")

    coin: str
    dex: str = ""
    size: float
    side: Literal["long", "short"]
    entry_px: float = 0.0
    mark_px: float = 0.0
    liquidation_px: float | None = None
    unrealized_pnl: float = 0.0
    leverage: float = 1.0
    margin_used: float = 0.0
    notional_usd: float = 0.0


class FillRecord(BaseModel):
    """Raw or aggregated Hyperliquid fill event."""

    model_config = ConfigDict(extra="ignore")

    tid: int
    oid: int
    time: int
    coin: str
    side: Literal["B", "A"]
    px: float
    sz: float
    fee: float = 0.0
    closed_pnl: float = 0.0
    start_position: float = 0.0
    dir: str = ""
    hash: str = ""
    fee_token: str = "USDC"
    crossed: bool = True
    liquidation: dict[str, Any] | None = None


class FundingRecord(BaseModel):
    """Hourly Hyperliquid funding payment/receipt."""

    model_config = ConfigDict(extra="ignore")

    time: int
    coin: str
    usdc: float
    funding_rate: float = 0.0
    szi: float = 0.0


class LedgerEvent(BaseModel):
    """Non-funding ledger update (deposits, withdrawals, transfers, liquidations)."""

    model_config = ConfigDict(extra="ignore")

    time: int
    hash: str
    delta_type: str
    usdc: float = 0.0
    coin: str = "USDC"
    amount: float = 0.0
    is_external_flow: bool = False
    raw_delta: dict[str, Any] = Field(default_factory=dict)


class CompletedTrade(BaseModel):
    """Reconstructed round-trip perpetual trade from open to zero-position close."""

    model_config = ConfigDict(extra="ignore")

    address: str
    coin: str
    side: Literal["long", "short"]
    open_time: int
    close_time: int
    duration_ms: int
    entry_px: float
    exit_px: float
    max_size: float
    total_volume_usd: float
    gross_pnl: float
    total_fee: float
    funding_usd: float
    net_pnl: float
    roi_pct: float
    incomplete_entry: bool = False
    fill_count: int = 0
    oids: list[int] = Field(default_factory=list)


class LiquidationEvent(BaseModel):
    """Attributed liquidation record deduplicated by transaction hash."""

    model_config = ConfigDict(extra="ignore")

    time: int
    hash: str
    coin: str
    address: str
    role: Literal["liquidated", "counterparty"]
    liq_side: Literal["long", "short"]
    px: float
    sz: float
    notional_usd: float
    source: Literal["fill", "ledger"] = "fill"


class TraderProfileSummary(BaseModel):
    """Aggregated multi-DEX, Spot, Staking, and Cash-Flow profile for an address."""

    model_config = ConfigDict(extra="ignore")

    address: str
    perp_equity_usd: float = 0.0
    hip3_equity_usd: float = 0.0
    spot_equity_usd: float = 0.0
    staked_hype_usd: float = 0.0
    total_account_value_usd: float = 0.0
    all_time_pnl_usd: float = 0.0
    net_inflow_usd: float = 0.0
    positions: list[Position] = Field(default_factory=list)
    open_orders_count: int = 0
    completed_trades_count: int = 0


class Order(BaseModel):
    """Unified order model for backtest, paper, and live execution."""

    model_config = ConfigDict(extra="ignore")

    cloid: str
    coin: str
    dex: str = ""
    market_type: Literal["perp", "hip3", "spot"] = "perp"
    side: Literal["buy", "sell"]
    size: float
    limit_px: float | None = None
    order_type: Literal["ALO", "IOC", "LIMIT", "MARKET"] = "ALO"
    stop_loss_px: float | None = None
    reduce_only: bool = False
    strategy_id: str = ""
    created_at_ms: int = 0


class Signal(BaseModel):
    """Strategy output signal passed to brokers and risk guardian."""

    model_config = ConfigDict(extra="ignore")

    signal_id: str
    strategy_id: str
    coin: str
    dex: str = ""
    market_type: Literal["perp", "hip3", "spot"] = "perp"
    direction: Literal["long", "short", "close"]
    confidence: float = 1.0
    target_notional_usd: float = 0.0
    expected_px: float = 0.0
    stop_loss_px: float | None = None
    take_profit_px: float | None = None
    reason: str = ""
    created_at_ms: int = 0


class PredictionMarket(BaseModel):
    """Normalized prediction market contract from Polymarket or Kalshi."""

    model_config = ConfigDict(extra="ignore")

    source: Literal["polymarket", "kalshi"]
    market_id: str
    title: str
    question: str = ""
    yes_prob: float
    no_prob: float
    volume_24h: float = 0.0
    updated_at_ms: int = 0
    delta_prob_15m: float = 0.0
    delta_prob_1h: float = 0.0
