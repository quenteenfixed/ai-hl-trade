from __future__ import annotations

import pytest
from sqlalchemy import select

from backend.backtest.engine import BacktestConfig, BacktestEngine
from backend.backtest.paper_broker import PaperBroker, simulate_l2_fill
from backend.core.models import FillRecord, FundingRecord, Signal
from backend.data.db import DatabaseManager, paper_equity_curve, paper_orders, paper_positions


def test_backtest_engine_friction_and_outlier_trimming() -> None:
    fills = [
        # Trade 1: Win +1000
        FillRecord(tid=1, oid=1, time=1_000_000, coin="BTC", side="B", px=50000.0, sz=1.0, fee=10.0, start_position=0.0),
        FillRecord(tid=2, oid=2, time=2_000_000, coin="BTC", side="A", px=51000.0, sz=1.0, fee=10.0, closed_pnl=1000.0, start_position=1.0),
        # Trade 2: Win +2000
        FillRecord(tid=3, oid=3, time=3_000_000, coin="ETH", side="B", px=3000.0, sz=10.0, fee=10.0, start_position=0.0),
        FillRecord(tid=4, oid=4, time=4_000_000, coin="ETH", side="A", px=3200.0, sz=10.0, fee=10.0, closed_pnl=2000.0, start_position=10.0),
        # Trade 3: Small win +200
        FillRecord(tid=5, oid=5, time=5_000_000, coin="SOL", side="B", px=100.0, sz=10.0, fee=1.0, start_position=0.0),
        FillRecord(tid=6, oid=6, time=6_000_000, coin="SOL", side="A", px=120.0, sz=10.0, fee=1.0, closed_pnl=200.0, start_position=10.0),
        # Trade 4: Loss -300
        FillRecord(tid=7, oid=7, time=7_000_000, coin="SOL", side="B", px=120.0, sz=10.0, fee=1.0, start_position=0.0),
        FillRecord(tid=8, oid=8, time=8_000_000, coin="SOL", side="A", px=90.0, sz=10.0, fee=1.0, closed_pnl=-300.0, start_position=10.0),
    ]
    funding = [FundingRecord(time=1_500_000, coin="BTC", usdc=15.0)]

    cfg = BacktestConfig(initial_capital_usd=10_000.0, slippage_pct=0.001, exclude_top_outliers=2)
    report = BacktestEngine(cfg).run_trader_replay("0xtest", fills, funding)

    assert report.total_trades == 4
    assert report.winning_trades == 3
    assert report.losing_trades == 1
    assert report.win_rate_pct == pytest.approx(75.0)
    assert report.slippage_drag_usd > 0
    assert report.ideal_net_pnl_usd > report.net_pnl_usd
    # Top 2 winners (+2000 and +1000) trimmed -> only small win & loss remain -> negative or much smaller
    assert report.outlier_trimmed_pnl_usd < 0
    assert report.max_drawdown_usd > 0
    assert len(report.equity_curve) == 5


def test_simulate_l2_fill_walks_depth_not_mid_px() -> None:
    l2_book = {
        "levels": [
            [{"px": "99.0", "sz": "100"}, {"px": "98.0", "sz": "200"}],  # bids
            [{"px": "100.0", "sz": "50"}, {"px": "102.0", "sz": "100"}],  # asks
        ]
    }
    # Buy $10,100 -> consumes all 50 @ $100 ($5,000) + 50 @ $102 ($5,100) = 100 units, avg_px = $101.0
    res = simulate_l2_fill(l2_book, side="buy", target_notional_usd=10_100.0)
    assert res.best_px == pytest.approx(100.0)
    assert res.filled_size == pytest.approx(100.0)
    assert res.avg_fill_px == pytest.approx(101.0)
    assert res.slippage_pct == pytest.approx(0.01)
    assert res.fully_filled is True


@pytest.mark.asyncio
async def test_paper_broker_execution_funding_and_persistence() -> None:
    db = DatabaseManager("sqlite+aiosqlite:///:memory:")
    await db.init_db()

    try:
        broker = PaperBroker(initial_cash_usd=10_000.0, taker_fee_rate=0.00035, db=db)
        l2_book = {
            "levels": [
                [{"px": "99.5", "sz": "100"}, {"px": "99.0", "sz": "200"}],
                [{"px": "100.0", "sz": "50"}, {"px": "102.0", "sz": "100"}],
            ]
        }

        open_sig = Signal(
            signal_id="sig-1",
            strategy_id="s1_smart_money",
            coin="SOL",
            direction="long",
            target_notional_usd=10_100.0,
            expected_px=100.0,
            stop_loss_px=95.0,
            created_at_ms=1000,
        )
        fill = await broker.execute_signal(open_sig, l2_book, ts_ms=1000)
        assert fill is not None
        assert fill.avg_fill_px == pytest.approx(101.0)
        assert ("s1_smart_money", "SOL", "") in broker.positions

        # Apply 1h positive funding -> long pays
        funding_pmt = await broker.apply_hourly_funding("SOL", funding_rate_1h=0.0001, mark_px=105.0)
        assert funding_pmt < 0

        # Mark to market at $110 -> unrealized profit = (110 - 101) * 100 = +900
        eq = await broker.mark_to_market({"SOL": 110.0}, ts_ms=2000)
        assert eq > 10_800.0

        # Close position against bids (100 @ 99.5? Let's provide higher bid)
        close_book = {
            "levels": [
                [{"px": "110.0", "sz": "200"}],
                [{"px": "110.5", "sz": "200"}],
            ]
        }
        close_sig = Signal(
            signal_id="sig-2",
            strategy_id="s1_smart_money",
            coin="SOL",
            direction="close",
            expected_px=110.0,
            created_at_ms=3000,
        )
        await broker.execute_signal(close_sig, close_book, ts_ms=3000)
        assert ("s1_smart_money", "SOL", "") not in broker.positions

        async with db.session() as sess:
            orders = (await sess.execute(select(paper_orders))).fetchall()
            pos_rows = (await sess.execute(select(paper_positions))).fetchall()
            eq_rows = (await sess.execute(select(paper_equity_curve))).fetchall()
            assert len(orders) == 2
            assert len(pos_rows) == 0
            assert len(eq_rows) == 1
    finally:
        await db.close()
