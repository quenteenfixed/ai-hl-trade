from __future__ import annotations

import pytest

from backend.core.models import (
    LiquidationEvent,
    MarketMeta,
    Position,
    PredictionMarket,
    SpotPairInfo,
)
from backend.strategies.base import StrategyContext
from backend.strategies.s1_smart_money import (
    SmartMoneyCandidate,
    SmartMoneyConsensusStrategy,
    TraderOpenEvent,
)
from backend.strategies.s2_liq_reversion import LiquidationReversionStrategy
from backend.strategies.s3_funding_arb import FundingArbStrategy
from backend.strategies.s4_macro_filter import MacroRegimeFilter


@pytest.mark.asyncio
async def test_s1_smart_money_pool_filter_and_consensus() -> None:
    s1 = SmartMoneyConsensusStrategy(mode="paper", allocated_capital_usd=4_000.0)

    candidates = [
        SmartMoneyCandidate("0xGood1", 25, 3 * 3600_000, 2.1, 0.55, 2.0),
        SmartMoneyCandidate("0xGood2", 30, 4 * 3600_000, 1.8, 0.50, 1.8),
        SmartMoneyCandidate("0xGood3", 22, 2.5 * 3600_000, 1.7, 0.48, 1.6),
        # Rejected: HFT (< 2h median hold)
        SmartMoneyCandidate("0xBot", 100, 10 * 60_000, 2.5, 0.60, 3.0),
        # Rejected: Spot-perp hedger
        SmartMoneyCandidate("0xHedger", 50, 5 * 3600_000, 2.0, 0.70, 2.5, is_spot_perp_hedger=True),
        # Rejected: Abnormal inflow holding losers
        SmartMoneyCandidate("0xMartingale", 40, 6 * 3600_000, 1.9, 0.60, 2.0, abnormal_inflow_holding=True),
    ]
    pool = s1.refresh_pool(candidates)
    assert pool == {"0xgood1", "0xgood2", "0xgood3"}

    now = 10_000_000
    for addr in ("0xGood1", "0xGood2", "0xGood3"):
        s1.record_trader_event(TraderOpenEvent(address=addr, coin="BTC", direction="long", ts_ms=now - 1000))

    ctx = StrategyContext(
        now_ms=now,
        markets={"BTC": MarketMeta(coin="BTC", mark_px=95000.0, oracle_px=95000.0)},
        whale_long_short_ratio=1.5,
    )
    sigs = await s1.on_tick(ctx)
    assert len(sigs) == 1
    assert sigs[0].direction == "long"
    assert sigs[0].coin == "BTC"
    assert sigs[0].stop_loss_px is not None

    # Now simulate 2 of 3 initiators closing -> >= 50% consensus exit
    s1.record_trader_event(TraderOpenEvent(address="0xGood1", coin="BTC", direction="close", ts_ms=now + 5000))
    s1.record_trader_event(TraderOpenEvent(address="0xGood2", coin="BTC", direction="close", ts_ms=now + 6000))
    ctx_exit = StrategyContext(
        now_ms=now + 10_000,
        markets={"BTC": MarketMeta(coin="BTC", mark_px=96000.0, oracle_px=96000.0)},
        open_positions={"BTC": Position(coin="BTC", size=0.01, side="long", entry_px=95000.0, mark_px=96000.0)},
    )
    exit_sigs = await s1.on_tick(ctx_exit)
    assert len(exit_sigs) == 1
    assert exit_sigs[0].direction == "close"
    assert exit_sigs[0].reason == "consensus_exit"


@pytest.mark.asyncio
async def test_s2_liquidation_cascade_reversion() -> None:
    s2 = LiquidationReversionStrategy(mode="paper", allocated_capital_usd=2_000.0)
    for v in [100_000.0, 120_000.0, 90_000.0, 110_000.0, 105_000.0]:
        s2.record_baseline_volume("ETH", v)

    base_ts = 20_000_000
    # Seed previous OI
    await s2.on_tick(
        StrategyContext(
            now_ms=base_ts,
            markets={"ETH": MarketMeta(coin="ETH", mark_px=3100.0, oracle_px=3100.0, open_interest=10_000.0)},
        )
    )

    # Large cascade 5m ago (early in 10m window), then tiny 2m tail -> velocity decayed
    await s2.on_liquidation(
        LiquidationEvent(
            time=base_ts + 60_000, hash="h1", coin="ETH", address="0xa", role="liquidated",
            liq_side="long", px=2950.0, sz=200.0, notional_usd=590_000.0
        ),
        StrategyContext(now_ms=base_ts + 60_000),
    )
    await s2.on_liquidation(
        LiquidationEvent(
            time=base_ts + 450_000, hash="h2", coin="ETH", address="0xb", role="liquidated",
            liq_side="long", px=2960.0, sz=2.0, notional_usd=5_920.0
        ),
        StrategyContext(now_ms=base_ts + 450_000),
    )

    ctx = StrategyContext(
        now_ms=base_ts + 480_000,
        markets={"ETH": MarketMeta(coin="ETH", mark_px=2970.0, oracle_px=3020.0, open_interest=8_500.0)},
        l2_books={
            "ETH": {
                "levels": [
                    [{"px": "2969.0", "sz": "30"}],
                    [{"px": "2971.0", "sz": "30"}],
                ]
            }
        },
    )
    sigs = await s2.on_tick(ctx)
    assert len(sigs) == 1
    assert sigs[0].direction == "long"
    # Stop loss must be 0.8% below extreme wick ($2950 * 0.992)
    assert sigs[0].stop_loss_px == pytest.approx(2950.0 * (1.0 - 0.008))


@pytest.mark.asyncio
async def test_s3_funding_arb_and_hip3_basis_monitor() -> None:
    s3 = FundingArbStrategy(mode="paper", allocated_capital_usd=4_000.0)
    for _ in range(6):
        s3.record_hourly_funding("HYPE", 0.60)  # 60% APR > 30%, payback < 24h

    ctx = StrategyContext(
        now_ms=1000,
        markets={
            "HYPE": MarketMeta(coin="HYPE", market_type="perp", mark_px=25.0, oracle_px=25.0),
            "xyz:SP500": MarketMeta(
                coin="xyz:SP500", dex="xyz", market_type="hip3",
                mark_px=6060.0, oracle_px=6000.0, basis_rate=0.01
            ),
        },
        spot_pairs={
            "HYPE/USDC": SpotPairInfo(token_index=107, raw_name="@107", pair_name="HYPE/USDC", base_token="HYPE", mark_px=25.0)
        },
    )
    open_sigs = await s3.on_tick(ctx)
    assert len(open_sigs) == 2
    assert {s.direction for s in open_sigs} == {"long", "short"}
    assert len(s3.hip3_alerts) == 1
    assert s3.hip3_alerts[0]["coin"] == "xyz:SP500"

    # Simulate 3 consecutive hours of < 5% APR -> paired exit
    for _ in range(3):
        s3.record_hourly_funding("HYPE", 0.02)
        exit_sigs = await s3.on_tick(ctx)
    assert len(exit_sigs) == 2
    assert all(s.direction == "close" for s in exit_sigs)


def test_s4_macro_filter_scales_entries_but_preserves_exits() -> None:
    s4 = MacroRegimeFilter(mode="paper", params={"monitored_market_ids": ["fomc-1"], "shock_size_multiplier": 0.5})
    ctx = StrategyContext(
        now_ms=5000,
        prediction_markets=[
            PredictionMarket(
                source="polymarket", market_id="fomc-1", title="FOMC Cut",
                yes_prob=0.80, no_prob=0.20, delta_prob_1h=0.15
            )
        ],
    )
    sigs = [
        # Directional entry -> scaled 0.5x
        __import__("backend.core.models", fromlist=["Signal"]).Signal(
            signal_id="e1", strategy_id="s1", coin="BTC", direction="long", target_notional_usd=1000.0
        ),
        # Close signal -> untouched
        __import__("backend.core.models", fromlist=["Signal"]).Signal(
            signal_id="c1", strategy_id="s1", coin="ETH", direction="close", target_notional_usd=0.0
        ),
    ]
    out = s4.filter_signals(sigs, ctx)
    assert len(out) == 2
    assert out[0].target_notional_usd == pytest.approx(500.0)
    assert out[1].direction == "close"
