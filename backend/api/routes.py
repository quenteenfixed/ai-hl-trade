from __future__ import annotations

import time
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field
from sqlalchemy import desc, select

from backend.backtest.engine import BacktestConfig, BacktestEngine
from backend.core.models import FillRecord, FundingRecord, Signal
from backend.data.analytics import (
    attribute_liquidations,
    build_trader_profile_summary,
    calculate_cash_flow,
    compute_spot_and_staked_equity,
    compute_whale_long_short_metrics,
    reconstruct_completed_trades,
)
from backend.data.db import (
    market_snapshots,
    paper_equity_curve,
    paper_orders,
    paper_positions,
    prediction_markets,
)
from backend.data.sync_service import sync_markets, sync_prediction_markets

router = APIRouter(prefix="/api")


class StrategyUpdateReq(BaseModel):
    mode: Literal["off", "paper", "live"] | None = None
    allocated_capital_usd: float | None = None
    params: dict[str, Any] | None = None


class BacktestReq(BaseModel):
    address: str = "0xbf732ea04197942783e34730ed6e0f6099575d58"
    initial_capital_usd: float = 10_000.0
    slippage_pct: float = 0.0008
    exclude_top_outliers: int = 2
    use_funding: bool = True
    demo_mode: bool = False


class SimulateOrderReq(BaseModel):
    strategy_id: str = "s1_smart_money"
    coin: str = "BTC"
    direction: Literal["long", "short", "close"] = "long"
    target_notional_usd: float = 1_000.0
    stop_loss_pct: float = 0.02


@router.get("/health")
async def health(request: Request) -> dict[str, Any]:
    state = request.app.state.ctx
    db_ok = await state.db.health_check()
    return {
        "status": "ok" if db_ok else "degraded",
        "db": db_ok,
        "rate_limiter_usage": round(state.hl_client.rate_limiter.usage_ratio, 4),
        "risk_locked": state.guardian.is_locked(),
        "ts_ms": int(time.time() * 1000),
    }


@router.get("/markets")
async def get_markets(request: Request, refresh: bool = False) -> dict[str, Any]:
    state = request.app.state.ctx
    if refresh:
        try:
            await sync_markets(state.hl_client, state.db)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Hyperliquid sync failed: {exc}")

    async with state.db.session() as sess:
        rows = (
            await sess.execute(
                select(market_snapshots).order_by(desc(market_snapshots.c.volume_24h))
            )
        ).mappings().all()

    return {"count": len(rows), "markets": [dict(r) for r in rows]}


@router.get("/trader/{address}")
async def get_trader_profile(request: Request, address: str) -> dict[str, Any]:
    state = request.app.state.ctx
    hl = state.hl_client
    addr = address.strip()
    try:
        dexs = await hl.get_perp_dexs()
        perp_eq, hip3_eq, positions = await hl.get_all_clearinghouse_states(addr, dexs=dexs)
        open_orders = await hl.get_all_open_orders(addr, dexs=dexs)
        spot_state = await hl.get_spot_clearinghouse_state(addr)
        delegator = await hl.get_delegator_summary(addr)
        _pairs, spot_px_map = await hl.get_spot_markets()
        portfolio = await hl.get_portfolio(addr)

        now_ms = int(time.time() * 1000)
        fills = await hl.get_user_fills_by_time(addr, start_time=0, end_time=now_ms)
        funding = await hl.get_user_funding(addr, start_time=0, end_time=now_ms)
        ledger = await hl.get_user_non_funding_ledger_updates(addr, start_time=0, end_time=now_ms)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Failed to fetch trader data: {exc}")

    spot_usd, staked_usd = compute_spot_and_staked_equity(spot_state, delegator, spot_px_map)
    all_time_pnl = 0.0
    for item in portfolio:
        if isinstance(item, list) and len(item) >= 2 and item[0] == "allTime":
            pnl_hist = item[1].get("pnlHistory", []) if isinstance(item[1], dict) else []
            if pnl_hist:
                all_time_pnl = float(pnl_hist[-1][1])

    completed = reconstruct_completed_trades(addr, fills, funding)
    summary = build_trader_profile_summary(
        address=addr,
        perp_equity=perp_eq,
        hip3_equity=hip3_eq,
        spot_equity=spot_usd,
        staked_hype_usd=staked_usd,
        all_time_pnl=all_time_pnl,
        positions=positions,
        open_orders_count=len(open_orders),
        completed_trades_count=len(completed),
    )
    cash_flow = calculate_cash_flow(summary.total_account_value_usd, all_time_pnl, ledger)
    liqs = attribute_liquidations(addr, fills, ledger)

    return {
        "summary": summary.model_dump(),
        "cash_flow": cash_flow,
        "completed_trades": [t.model_dump() for t in completed[-100:]],
        "recent_fills": [f.model_dump() for f in fills[-100:]],
        "open_orders": open_orders,
        "spot_balances": spot_state.get("balances", []),
        "ledger_events": [e.model_dump() for e in ledger[-100:]],
        "liquidations": [l.model_dump() for l in liqs[-50:]],
    }


@router.get("/whales/long-short")
async def get_whale_long_short(request: Request) -> dict[str, Any]:
    state = request.app.state.ctx
    metrics = compute_whale_long_short_metrics(state.whale_positions)
    return metrics


@router.get("/predictions")
async def get_predictions(request: Request, refresh: bool = False) -> dict[str, Any]:
    state = request.app.state.ctx
    if refresh:
        try:
            await sync_prediction_markets(state.pred_client, state.db, limit=30)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Prediction sync failed: {exc}")

    async with state.db.session() as sess:
        rows = (
            await sess.execute(
                select(prediction_markets).order_by(desc(prediction_markets.c.volume_24h))
            )
        ).mappings().all()
    return {"count": len(rows), "markets": [dict(r) for r in rows]}


@router.post("/backtest/run")
async def run_backtest(request: Request, req: BacktestReq) -> dict[str, Any]:
    state = request.app.state.ctx
    fills: list[FillRecord] = []
    funding: list[FundingRecord] = []

    if req.demo_mode:
        fills = [
            FillRecord(tid=1, oid=1, time=1_700_000_000_000, coin="BTC", side="B", px=90000.0, sz=0.2, fee=6.3, start_position=0.0),
            FillRecord(tid=2, oid=2, time=1_700_020_000_000, coin="BTC", side="A", px=93000.0, sz=0.2, fee=6.5, closed_pnl=600.0, start_position=0.2),
            FillRecord(tid=3, oid=3, time=1_700_040_000_000, coin="ETH", side="B", px=3100.0, sz=3.0, fee=3.2, start_position=0.0),
            FillRecord(tid=4, oid=4, time=1_700_060_000_000, coin="ETH", side="A", px=3020.0, sz=3.0, fee=3.1, closed_pnl=-240.0, start_position=3.0),
            FillRecord(tid=5, oid=5, time=1_700_080_000_000, coin="HYPE", side="B", px=24.0, sz=200.0, fee=1.6, start_position=0.0),
            FillRecord(tid=6, oid=6, time=1_700_120_000_000, coin="HYPE", side="A", px=27.5, sz=200.0, fee=1.9, closed_pnl=700.0, start_position=200.0),
        ]
        funding = [FundingRecord(time=1_700_010_000_000, coin="BTC", usdc=-2.5)]
    else:
        try:
            now_ms = int(time.time() * 1000)
            fills = await state.hl_client.get_user_fills_by_time(req.address, start_time=0, end_time=now_ms)
            funding = await state.hl_client.get_user_funding(req.address, start_time=0, end_time=now_ms)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Failed to fetch fills for backtest: {exc}")

    cfg = BacktestConfig(
        initial_capital_usd=req.initial_capital_usd,
        slippage_pct=req.slippage_pct,
        exclude_top_outliers=req.exclude_top_outliers,
        use_funding=req.use_funding,
    )
    report = BacktestEngine(cfg).run_trader_replay(req.address, fills, funding)
    return report.model_dump()


@router.get("/console/state")
async def get_console_state(request: Request) -> dict[str, Any]:
    state = request.app.state.ctx
    strategies_info = [
        {
            "strategy_id": s.strategy_id,
            "mode": s.mode,
            "allocated_capital_usd": s.allocated_capital_usd,
            "params": s.params,
        }
        for s in state.strategies.values()
    ]

    async with state.db.session() as sess:
        orders_rows = (
            await sess.execute(select(paper_orders).order_by(desc(paper_orders.c.id)).limit(50))
        ).mappings().all()
        pos_rows = (await sess.execute(select(paper_positions))).mappings().all()
        eq_rows = (
            await sess.execute(
                select(paper_equity_curve).order_by(desc(paper_equity_curve.c.ts_ms)).limit(200)
            )
        ).mappings().all()

    return {
        "strategies": strategies_info,
        "paper": {
            "initial_cash_usd": state.paper_broker.initial_cash_usd,
            "cash_balance_usd": state.paper_broker.cash_balance_usd,
            "unrealized_pnl_usd": state.paper_broker.total_unrealized_pnl,
            "total_equity_usd": state.paper_broker.total_equity_usd,
            "positions": [dict(r) for r in pos_rows],
            "orders": [dict(r) for r in orders_rows],
            "equity_curve": [dict(r) for r in reversed(eq_rows)],
        },
        "risk": {
            "locked": state.guardian.is_locked(),
            "killed": state.guardian.killed,
            "circuit_breaker_reason": state.guardian.circuit_breaker_reason,
            "ws_watchdog_tripped": state.guardian.ws_watchdog_tripped,
            "max_leverage": state.guardian.max_leverage,
            "daily_drawdown_pct": state.guardian.daily_drawdown_pct,
        },
        "alerts": state.notifier.sent_alerts[-20:],
    }


@router.post("/console/strategy/{strategy_id}")
async def update_strategy(
    request: Request, strategy_id: str, req: StrategyUpdateReq
) -> dict[str, Any]:
    state = request.app.state.ctx
    strat = state.strategies.get(strategy_id)
    if strat is None:
        raise HTTPException(status_code=404, detail=f"Strategy {strategy_id} not found")

    if req.mode is not None:
        strat.set_mode(req.mode)
    if req.allocated_capital_usd is not None:
        strat.allocated_capital_usd = req.allocated_capital_usd
    if req.params is not None:
        strat.update_params(req.params)

    return {
        "strategy_id": strat.strategy_id,
        "mode": strat.mode,
        "allocated_capital_usd": strat.allocated_capital_usd,
        "params": strat.params,
    }


@router.post("/console/paper/simulate-order")
async def simulate_paper_order(request: Request, req: SimulateOrderReq) -> dict[str, Any]:
    """Execute a simulated order through RiskGuardian -> PaperBroker using a synthetic or live L2 book."""
    state = request.app.state.ctx
    now_ms = int(time.time() * 1000)

    # Try live L2 book, fallback to realistic synthetic L2 book if offline
    l2_book: dict[str, Any] | None = None
    mid_px = 95000.0 if req.coin == "BTC" else (3200.0 if req.coin == "ETH" else 25.0)
    try:
        live_book = await state.hl_client.get_l2_book(req.coin)
        if live_book.get("levels"):
            l2_book = live_book
            b0 = float(live_book["levels"][0][0]["px"])
            a0 = float(live_book["levels"][1][0]["px"])
            mid_px = (b0 + a0) / 2.0
    except Exception:
        pass

    if l2_book is None:
        l2_book = {
            "levels": [
                [{"px": str(mid_px * 0.9995), "sz": "100"}, {"px": str(mid_px * 0.999), "sz": "500"}],
                [{"px": str(mid_px * 1.0005), "sz": "100"}, {"px": str(mid_px * 1.001), "sz": "500"}],
            ]
        }

    # Validate via RiskGuardian before PaperBroker
    from backend.core.models import Order, Position
    from backend.risk.guardian import AccountRiskState

    est_sz = req.target_notional_usd / mid_px if mid_px > 0 else 0.0
    sl_px = (
        mid_px * (1.0 - req.stop_loss_pct)
        if req.direction == "long"
        else mid_px * (1.0 + req.stop_loss_pct)
    )
    order = Order(
        cloid=f"sim-{now_ms}",
        coin=req.coin,
        side="buy" if req.direction == "long" else "sell",
        size=est_sz,
        limit_px=mid_px,
        stop_loss_px=sl_px if req.direction != "close" else None,
        reduce_only=(req.direction == "close"),
        strategy_id=req.strategy_id,
        created_at_ms=now_ms,
    )
    acct_positions = [
        Position(
            coin=p.coin,
            dex=p.dex,
            size=p.size if p.side == "long" else -p.size,
            side=p.side,
            entry_px=p.entry_px,
            mark_px=p.mark_px,
            notional_usd=p.size * p.mark_px,
        )
        for p in state.paper_broker.positions.values()
    ]
    acct_state = AccountRiskState(
        equity_usd=state.paper_broker.total_equity_usd,
        day_start_equity_usd=state.paper_broker.initial_cash_usd,
        positions=acct_positions,
    )
    decision = state.guardian.approve(order, acct_state, l2_book=l2_book, now_ms=now_ms)
    if not decision.approved:
        raise HTTPException(status_code=403, detail=f"Blocked by RiskGuardian: {decision.reason}")

    sig = Signal(
        signal_id=f"ui-{now_ms}",
        strategy_id=req.strategy_id,
        coin=req.coin,
        direction=req.direction,
        target_notional_usd=req.target_notional_usd,
        expected_px=mid_px,
        stop_loss_px=sl_px if req.direction != "close" else None,
        reason="manual_ui_simulation",
        created_at_ms=now_ms,
    )
    fill = await state.paper_broker.execute_signal(sig, l2_book, ts_ms=now_ms)
    await state.paper_broker.mark_to_market({req.coin: mid_px}, ts_ms=now_ms)
    return {"approved": True, "fill": fill.__dict__ if fill else None}


@router.post("/console/emergency-kill")
async def emergency_kill(request: Request) -> dict[str, Any]:
    state = request.app.state.ctx
    res = await state.guardian.trigger_emergency_kill("web_console_kill")
    return res


@router.post("/console/risk-reset")
async def risk_reset(request: Request) -> dict[str, Any]:
    state = request.app.state.ctx
    state.guardian.reset_lock()
    return {"locked": False}


@router.websocket("/ws/stream")
async def ws_stream(websocket: WebSocket) -> None:
    await websocket.accept()
    state = websocket.app.state.ctx
    try:
        while True:
            await websocket.send_json(
                {
                    "type": "heartbeat",
                    "ts_ms": int(time.time() * 1000),
                    "paper_equity": state.paper_broker.total_equity_usd,
                    "risk_locked": state.guardian.is_locked(),
                }
            )
            await _ws_sleep(3.0)
    except WebSocketDisconnect:
        return


async def _ws_sleep(sec: float) -> None:
    import asyncio

    await asyncio.sleep(sec)
