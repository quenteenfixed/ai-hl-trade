from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

from backend.api.routes import router as api_router
from backend.backtest.paper_broker import PaperBroker
from backend.core.models import Position
from backend.data.db import DatabaseManager
from backend.data.hl_client import HyperliquidClient
from backend.data.pred_client import PredictionMarketClient
from backend.notify.telegram_bot import TelegramNotifier
from backend.risk.guardian import RiskGuardian
from backend.strategies.base import BaseStrategy
from backend.strategies.s1_smart_money import SmartMoneyConsensusStrategy
from backend.strategies.s2_liq_reversion import LiquidationReversionStrategy
from backend.strategies.s3_funding_arb import FundingArbStrategy
from backend.strategies.s4_macro_filter import MacroRegimeFilter


@dataclass
class AppContext:
    """Shared application state wired into FastAPI app.state.ctx."""

    db: DatabaseManager
    hl_client: HyperliquidClient
    pred_client: PredictionMarketClient
    paper_broker: PaperBroker
    guardian: RiskGuardian
    notifier: TelegramNotifier
    strategies: dict[str, BaseStrategy] = field(default_factory=dict)
    whale_positions: dict[str, list[Position]] = field(default_factory=dict)


def create_app(database_url: str | None = None) -> FastAPI:
    """Application factory creating FastAPI instance with full lifespan."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        db = DatabaseManager(database_url)
        await db.init_db()
        hl_client = HyperliquidClient()
        pred_client = PredictionMarketClient()
        paper_broker = PaperBroker(initial_cash_usd=10_000.0, db=db)

        strategies: dict[str, BaseStrategy] = {
            "s1_smart_money": SmartMoneyConsensusStrategy(mode="paper"),
            "s2_liq_reversion": LiquidationReversionStrategy(mode="paper"),
            "s3_funding_arb": FundingArbStrategy(mode="paper"),
            "s4_macro_filter": MacroRegimeFilter(mode="paper"),
        }

        async def pause_all() -> None:
            for s in strategies.values():
                s.set_mode("off")

        notifier = TelegramNotifier()
        guardian = RiskGuardian(
            on_pause_all=pause_all,
            on_alert=notifier.send_alert,
        )

        app.state.ctx = AppContext(
            db=db,
            hl_client=hl_client,
            pred_client=pred_client,
            paper_broker=paper_broker,
            guardian=guardian,
            notifier=notifier,
            strategies=strategies,
        )
        try:
            yield
        finally:
            await asyncio.gather(
                hl_client.close(),
                pred_client.close(),
                notifier.close(),
                db.close(),
                return_exceptions=True,
            )

    app = FastAPI(
        title="Hyperliquid + Prediction Market Quant System",
        version="0.3.0",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(api_router)

    frontend_path = Path(__file__).resolve().parent.parent / "frontend" / "index.html"

    @app.get("/", include_in_schema=False)
    async def serve_console() -> FileResponse:
        return FileResponse(frontend_path)

    return app


app = create_app()
