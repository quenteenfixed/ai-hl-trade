from __future__ import annotations

import time
import pytest
from httpx import ASGITransport, AsyncClient

from backend.core.models import MarketMeta, Order, Position
from backend.main import create_app
from backend.notify.telegram_bot import TelegramNotifier
from backend.risk.guardian import AccountRiskState, RiskGuardian


@pytest.mark.asyncio
async def test_risk_guardian_stop_loss_requirement_and_single_loss_limit() -> None:
    guardian = RiskGuardian(max_single_loss_pct=0.015)  # 1.5% limit = $150 on $10k equity
    acct = AccountRiskState(equity_usd=10_000.0, day_start_equity_usd=10_000.0)
    mkt = MarketMeta(coin="BTC", mark_px=90000.0, oracle_px=90000.0)

    # 1. Reject if stop loss is missing for perp/hip3
    order_no_sl = Order(
        cloid="o1", coin="BTC", side="buy", size=0.1, limit_px=90000.0, stop_loss_px=None
    )
    dec = guardian.approve(order_no_sl, acct, market=mkt)
    assert dec.approved is False
    assert "missing_stop_loss_px" in dec.reason

    # 2. Reject if potential loss > 1.5% ($10k * 0.015 = $150).
    # Buying 0.02 BTC ($1,800 notional <= 30% $3,000), SL at 80k -> potential loss = 0.02 * 10,000 = $200 > $150
    order_excess_loss = Order(
        cloid="o2", coin="BTC", side="buy", size=0.02, limit_px=90000.0, stop_loss_px=80000.0
    )
    dec2 = guardian.approve(order_excess_loss, acct, market=mkt)
    assert dec2.approved is False
    assert "single_trade_risk_exceeded" in dec2.reason

    # 3. Approve if potential loss <= $150 and notional <= $3,000.
    # Buying 0.02 BTC at 90k ($1,800 notional), SL at 84k -> potential loss = 0.02 * 6000 = $120 <= $150
    order_ok = Order(
        cloid="o3", coin="BTC", side="buy", size=0.02, limit_px=90000.0, stop_loss_px=84000.0
    )
    dec3 = guardian.approve(order_ok, acct, market=mkt)
    assert dec3.approved is True


@pytest.mark.asyncio
async def test_risk_guardian_abnormal_spread_and_basis() -> None:
    guardian = RiskGuardian(max_spread_pct=0.003, max_basis_pct=0.02)
    acct = AccountRiskState(equity_usd=10_000.0, day_start_equity_usd=10_000.0)

    # Abnormal basis > 2.0% (|93000 - 90000| / 90000 = 3.33%)
    bad_basis_mkt = MarketMeta(coin="BTC", mark_px=93000.0, oracle_px=90000.0)
    order = Order(
        cloid="o4", coin="BTC", side="buy", size=0.01, limit_px=93000.0, stop_loss_px=92000.0
    )
    dec = guardian.approve(order, acct, market=bad_basis_mkt)
    assert dec.approved is False
    assert "abnormal_basis" in dec.reason

    # Abnormal spread > 0.30% (bids at 99, asks at 101 -> spread = 2 / 100 = 2.0%)
    good_mkt = MarketMeta(coin="XYZ", mark_px=100.0, oracle_px=100.0)
    wide_book = {
        "levels": [
            [{"px": "99.0", "sz": "100"}],
            [{"px": "101.0", "sz": "100"}],
        ]
    }
    order2 = Order(
        cloid="o5", coin="XYZ", side="buy", size=1.0, limit_px=100.0, stop_loss_px=99.5
    )
    dec2 = guardian.approve(order2, acct, market=good_mkt, l2_book=wide_book)
    assert dec2.approved is False
    assert "abnormal_spread" in dec2.reason


@pytest.mark.asyncio
async def test_risk_guardian_circuit_breaker_and_ws_watchdog() -> None:
    cancelled = False
    closed = False
    paused = False
    alerts: list[str] = []

    async def mock_cancel() -> None:
        nonlocal cancelled
        cancelled = True

    async def mock_close() -> None:
        nonlocal closed
        closed = True

    async def mock_pause() -> None:
        nonlocal paused
        paused = True

    async def mock_alert(lvl: str, title: str, msg: str) -> None:
        alerts.append(f"{lvl}:{title}")

    guardian = RiskGuardian(
        daily_drawdown_pct=0.05,
        ws_timeout_sec=30,
        on_cancel_all=mock_cancel,
        on_close_all=mock_close,
        on_pause_all=mock_pause,
        on_alert=mock_alert,
    )

    now = 1_000_000_000
    # 1. 5% daily drawdown ($10,000 down to $9,400 = 6% loss)
    bad_acct = AccountRiskState(
        equity_usd=9400.0, day_start_equity_usd=10_000.0, positions=[]
    )
    res = await guardian.inspect_account(bad_acct, ws_last_message_ms=now - 5000, now_ms=now)
    assert res["locked"] is True
    assert cancelled is True
    assert closed is True
    assert paused is True
    assert any("Circuit Breaker" in a for a in alerts)

    # 2. Check that guardian.approve rejects any new non-reduce-only orders while locked
    order = Order(cloid="o6", coin="BTC", side="buy", size=0.01, limit_px=90000.0, stop_loss_px=89000.0)
    assert guardian.approve(order, bad_acct, now_ms=now).approved is False

    # But reduce-only order is permitted even when locked
    reduce_order = Order(
        cloid="o7", coin="BTC", side="sell", size=0.01, limit_px=90000.0, reduce_only=True
    )
    assert guardian.approve(reduce_order, bad_acct, now_ms=now).approved is True

    # 3. Test WS watchdog (timeout 30s)
    guardian.reset_lock()
    cancelled = False
    res2 = await guardian.inspect_account(
        AccountRiskState(equity_usd=10_000.0, day_start_equity_usd=10_000.0),
        ws_last_message_ms=now - 35_000,
        now_ms=now,
    )
    assert res2["ws_watchdog_tripped"] is True
    assert cancelled is True


@pytest.mark.asyncio
async def test_telegram_notifier_commands() -> None:
    paused_strats: list[str] = []

    async def get_status() -> str:
        return "Equity: $10,500 | Positions: 1"

    async def pause_strat(s: str) -> str:
        paused_strats.append(s)
        return f"Strategy {s} paused."

    notifier = TelegramNotifier(
        get_status_fn=get_status,
        pause_strategy_fn=pause_strat,
    )

    assert "10,500" in await notifier.handle_command("/status")
    assert "paused" in await notifier.handle_command("/pause s1_smart_money")
    assert paused_strats == ["s1_smart_money"]

    # Kill command requires 2-step confirmation code
    rep1 = await notifier.handle_command("/kill")
    assert "CONFIRMATION REQUIRED" in rep1
    code = rep1.split("`")[1].split()[1]
    rep2 = await notifier.handle_command(f"/kill {code}")
    assert "Emergency kill executed" in rep2


@pytest.mark.asyncio
async def test_fastapi_endpoints_and_paper_simulation() -> None:
    app = create_app(database_url="sqlite+aiosqlite:///:memory:")

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Health check
            res = await client.get("/api/health")
            assert res.status_code == 200
            assert res.json()["status"] == "ok"

            # Console state
            c_res = await client.get("/api/console/state")
            assert c_res.status_code == 200
            data = c_res.json()
            assert len(data["strategies"]) == 4
            assert data["paper"]["total_equity_usd"] == 10000.0

            # Simulate paper order
            order_res = await client.post(
                "/api/console/paper/simulate-order",
                json={
                    "strategy_id": "s1_smart_money",
                    "coin": "BTC",
                    "direction": "long",
                    "target_notional_usd": 1000.0,
                    "stop_loss_pct": 0.015,
                },
            )
            assert order_res.status_code == 200
            assert order_res.json()["approved"] is True

            # Check console state updated with position
            c_res2 = await client.get("/api/console/state")
            pos = c_res2.json()["paper"]["positions"]
            assert len(pos) == 1
            assert pos[0]["coin"] == "BTC"
            assert pos[0]["side"] == "long"

            # Demo backtest
            bt_res = await client.post(
                "/api/backtest/run",
                json={"address": "0xany", "demo_mode": True},
            )
            assert bt_res.status_code == 200
            bt_data = bt_res.json()
            assert bt_data["total_trades"] == 3
            assert "win_rate_pct" in bt_data
