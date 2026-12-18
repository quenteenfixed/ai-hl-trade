from __future__ import annotations

import pytest

from backend.core.models import FillRecord, FundingRecord, LedgerEvent, Position
from backend.data.analytics import (
    attribute_liquidations,
    build_trader_profile_summary,
    calculate_cash_flow,
    compute_spot_and_staked_equity,
    compute_whale_long_short_metrics,
    reconstruct_completed_trades,
)

TEST_ADDR = "0xbf732ea04197942783e34730ed6e0f6099575d58"


def test_reconstruct_completed_trades_oid_agg_spot_filter_and_reverse_split() -> None:
    fills = [
        # Spot fill must be ignored
        FillRecord(
            tid=1, oid=10, time=100, coin="@107", side="B", px=20.0, sz=10.0, fee=0.1, start_position=0.0
        ),
        # Open long 2.0 BTC split across two fills sharing oid=20
        FillRecord(
            tid=2, oid=20, time=1000, coin="BTC", side="B", px=90000.0, sz=1.0, fee=9.0, start_position=0.0
        ),
        FillRecord(
            tid=3, oid=20, time=1001, coin="BTC", side="B", px=92000.0, sz=1.0, fee=9.2, start_position=1.0
        ),
        # Reverse position: sell 5.0 BTC at 95000 (closes +2.0 long, opens -3.0 short)
        FillRecord(
            tid=4,
            oid=30,
            time=2000,
            coin="BTC",
            side="A",
            px=95000.0,
            sz=5.0,
            fee=25.0,
            closed_pnl=8000.0,
            start_position=2.0,
        ),
        # Close -3.0 short at 93000
        FillRecord(
            tid=5,
            oid=40,
            time=3000,
            coin="BTC",
            side="B",
            px=93000.0,
            sz=3.0,
            fee=15.0,
            closed_pnl=6000.0,
            start_position=-3.0,
        ),
    ]
    funding = [
        FundingRecord(time=1500, coin="BTC", usdc=-5.0),
        FundingRecord(time=2500, coin="BTC", usdc=12.0),
    ]

    completed = reconstruct_completed_trades(TEST_ADDR, fills, funding_records=funding)
    assert len(completed) == 2

    # First round: Long 2.0 BTC (VWAP entry = 91000, exit = 95000)
    r1 = completed[0]
    assert r1.side == "long"
    assert r1.incomplete_entry is False
    assert r1.entry_px == pytest.approx(91000.0)
    assert r1.exit_px == pytest.approx(95000.0)
    assert r1.max_size == pytest.approx(2.0)
    assert r1.gross_pnl == pytest.approx(8000.0)
    # Fee: (9.0 + 9.2) + 25.0 * (2.0 / 5.0) = 18.2 + 10.0 = 28.2
    assert r1.total_fee == pytest.approx(28.2)
    assert r1.funding_usd == pytest.approx(-5.0)
    assert r1.net_pnl == pytest.approx(8000.0 - 28.2 - 5.0)

    # Second round: Short 3.0 BTC (entry = 95000, exit = 93000)
    r2 = completed[1]
    assert r2.side == "short"
    assert r2.incomplete_entry is False
    assert r2.entry_px == pytest.approx(95000.0)
    assert r2.exit_px == pytest.approx(93000.0)
    assert r2.max_size == pytest.approx(3.0)
    assert r2.gross_pnl == pytest.approx(6000.0)
    # Fee: 25.0 * (3.0 / 5.0) + 15.0 = 15.0 + 15.0 = 30.0
    assert r2.total_fee == pytest.approx(30.0)
    assert r2.funding_usd == pytest.approx(12.0)
    assert r2.net_pnl == pytest.approx(6000.0 - 30.0 + 12.0)


def test_reconstruct_incomplete_entry_when_start_position_nonzero() -> None:
    fills = [
        FillRecord(
            tid=1,
            oid=1,
            time=5000,
            coin="ETH",
            side="A",
            px=3200.0,
            sz=2.0,
            fee=3.2,
            closed_pnl=400.0,
            start_position=2.0,
        )
    ]
    completed = reconstruct_completed_trades(TEST_ADDR, fills)
    assert len(completed) == 1
    assert completed[0].incomplete_entry is True
    assert completed[0].side == "long"


def test_cash_flow_excludes_account_class_transfer() -> None:
    ledger = [
        LedgerEvent(time=100, hash="h1", delta_type="deposit", usdc=10000.0, is_external_flow=True),
        LedgerEvent(time=200, hash="h2", delta_type="accountClassTransfer", usdc=4000.0, is_external_flow=False),
        LedgerEvent(time=300, hash="h3", delta_type="withdraw", usdc=2500.0, is_external_flow=True),
    ]
    cf = calculate_cash_flow(account_value_usd=12000.0, all_time_pnl_usd=4500.0, ledger_events=ledger)

    assert cf["calibrated_net_inflow_usd"] == pytest.approx(7500.0)
    assert cf["external_deposits_usd"] == pytest.approx(10000.0)
    assert cf["external_withdrawals_usd"] == pytest.approx(2500.0)
    assert cf["external_net_inflow_usd"] == pytest.approx(7500.0)
    assert cf["internal_transfer_volume_usd"] == pytest.approx(4000.0)


def test_liquidation_attribution_subject_vs_counterparty_and_hash_dedup() -> None:
    fills = [
        # Queried address is liquidatedUser, side="A" -> long liquidation
        FillRecord(
            tid=1,
            oid=1,
            time=1000,
            coin="SOL",
            side="A",
            px=150.0,
            sz=100.0,
            hash="0xliq1",
            liquidation={"liquidatedUser": TEST_ADDR, "markPx": "150.0"},
        ),
        # Queried address is counterparty, side="A" -> short liquidation (inverted)
        FillRecord(
            tid=2,
            oid=2,
            time=2000,
            coin="BTC",
            side="A",
            px=90000.0,
            sz=1.0,
            hash="0xliq2",
            liquidation={"liquidatedUser": "0xother", "markPx": "90000.0"},
        ),
    ]
    ledger = [
        # Duplicate hash "0xliq1" from ledger must be deduplicated
        LedgerEvent(
            time=1000,
            hash="0xliq1",
            delta_type="liquidation",
            usdc=15000.0,
            coin="SOL",
            amount=100.0,
            raw_delta={"liquidatedNtlPos": "15000.0"},
        )
    ]

    events = attribute_liquidations(TEST_ADDR, fills, ledger)
    assert len(events) == 2
    assert events[0].role == "liquidated"
    assert events[0].liq_side == "long"
    assert events[1].role == "counterparty"
    assert events[1].liq_side == "short"


def test_spot_staked_profile_and_whale_long_short_metrics() -> None:
    spot_state = {"balances": [{"coin": "USDC", "total": "5000"}, {"coin": "HYPE", "total": "100"}]}
    delegator_summary = {"delegated": "200", "undelegating": "50"}
    price_map = {"USDC": 1.0, "HYPE": 25.0}

    spot_usd, staked_usd = compute_spot_and_staked_equity(spot_state, delegator_summary, price_map)
    assert spot_usd == pytest.approx(5000.0 + 100 * 25.0)
    assert staked_usd == pytest.approx(250 * 25.0)

    pos1 = Position(
        coin="BTC", dex="", size=1.0, side="long", entry_px=90000.0, mark_px=95000.0,
        liquidation_px=92000.0, notional_usd=95000.0
    )
    pos2 = Position(
        coin="xyz:SP500", dex="xyz", size=-10.0, side="short", entry_px=6000.0, mark_px=6050.0,
        liquidation_px=7500.0, notional_usd=60500.0
    )

    summary = build_trader_profile_summary(
        address=TEST_ADDR,
        perp_equity=20000.0,
        hip3_equity=10000.0,
        spot_equity=spot_usd,
        staked_hype_usd=staked_usd,
        all_time_pnl=15000.0,
        positions=[pos1, pos2],
        open_orders_count=2,
        completed_trades_count=10,
    )
    assert summary.total_account_value_usd == pytest.approx(20000.0 + 10000.0 + 7500.0 + 6250.0)
    assert summary.net_inflow_usd == pytest.approx(summary.total_account_value_usd - 15000.0)

    ls = compute_whale_long_short_metrics({"0xa": [pos1], "0xb": [pos2]})
    assert ls["total_long_usd"] == pytest.approx(95000.0)
    assert ls["total_short_usd"] == pytest.approx(60500.0)
    assert ls["liq_distance_buckets"]["0-5%"] == 1
    assert ls["liq_distance_buckets"]["15-30%"] == 1
