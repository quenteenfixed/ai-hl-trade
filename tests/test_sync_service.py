from __future__ import annotations

import pytest
from sqlalchemy import select

from backend.core.models import FillRecord, FundingRecord, LedgerEvent
from backend.data.db import DatabaseManager, trader_fills, whale_candidates, ws_trades
from backend.data.sync_service import (
    record_ws_trades,
    sync_trader_fills,
    sync_trader_funding,
    sync_trader_ledger,
)


class _FakeHLClient:
    def __init__(self) -> None:
        self.fill_calls: list[int] = []
        self.funding_calls: list[int] = []
        self.ledger_calls: list[int] = []

    async def get_user_fills_by_time(
        self, address: str, start_time: int, end_time: int | None = None, aggregate_by_time: bool = True
    ) -> list[FillRecord]:
        self.fill_calls.append(start_time)
        if start_time == 0:
            # Simulate a full 2000-row page ending at ts=1000
            return [
                FillRecord(
                    tid=i,
                    oid=100 + i,
                    time=1000 if i == 1999 else 500 + (i // 10),
                    coin="BTC",
                    side="B",
                    px=90000.0,
                    sz=0.01,
                )
                for i in range(2000)
            ]
        if start_time == 1000:
            # Same-millisecond event at ts=1000 + new event at ts=1005
            return [
                FillRecord(tid=1999, oid=2099, time=1000, coin="BTC", side="B", px=90000.0, sz=0.01),
                FillRecord(tid=2000, oid=2100, time=1000, coin="ETH", side="B", px=3000.0, sz=1.0),
                FillRecord(tid=2001, oid=2101, time=1005, coin="ETH", side="A", px=3100.0, sz=1.0),
            ]
        return []

    async def get_user_funding(
        self, address: str, start_time: int, end_time: int | None = None
    ) -> list[FundingRecord]:
        self.funding_calls.append(start_time)
        return [FundingRecord(time=1000, coin="BTC", usdc=-1.5, funding_rate=0.0001, szi=0.5)]

    async def get_user_non_funding_ledger_updates(
        self, address: str, start_time: int, end_time: int | None = None
    ) -> list[LedgerEvent]:
        self.ledger_calls.append(start_time)
        return [
            LedgerEvent(
                time=1000,
                hash="0x1",
                delta_type="accountClassTransfer",
                usdc=500.0,
                is_external_flow=False,
            )
        ]


@pytest.mark.asyncio
async def test_incremental_sync_uses_last_ts_cursor_not_plus_one() -> None:
    db = DatabaseManager("sqlite+aiosqlite:///:memory:")
    await db.init_db()
    hl = _FakeHLClient()

    try:
        addr = "0xbf732ea04197942783e34730ed6e0f6099575d58"
        saved = await sync_trader_fills(hl, db, addr)  # type: ignore[arg-type]

        # Must paginate with cursor=1000 (not 1001!) so tid=2000 at ts=1000 is not lost
        assert hl.fill_calls == [0, 1000]
        assert saved == 2002  # 2000 + 2 new (tid=1999 deduplicated)

        async with db.session() as sess:
            rows = (await sess.execute(select(trader_fills))).fetchall()
            assert len(rows) == 2002
            assert await db.get_sync_cursor(addr, "fills") == 1005

        await sync_trader_funding(hl, db, addr)  # type: ignore[arg-type]
        await sync_trader_ledger(hl, db, addr)  # type: ignore[arg-type]
        assert hl.funding_calls == [0]
        assert hl.ledger_calls == [0]
        assert await db.get_sync_cursor(addr, "funding") == 1000
        assert await db.get_sync_cursor(addr, "ledger") == 1000
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_ws_trade_dedup_and_whale_capture() -> None:
    db = DatabaseManager("sqlite+aiosqlite:///:memory:")
    await db.init_db()

    try:
        trades = [
            {
                "time": 1700000000000,
                "coin": "BTC",
                "tid": 1,
                "px": "95000.0",
                "sz": "0.5",
                "side": "B",
                "users": ["0xBuyer1", "0xSeller1"],
                "hash": "0xh1",
            },
            # Duplicate (time, coin, tid)
            {
                "time": 1700000000000,
                "coin": "BTC",
                "tid": 1,
                "px": "95000.0",
                "sz": "0.5",
                "side": "B",
                "users": ["0xBuyer1", "0xSeller1"],
                "hash": "0xh1",
            },
        ]
        inserted = await record_ws_trades(db, trades, large_trade_threshold_usd=25000.0)
        assert inserted == 1

        async with db.session() as sess:
            ws_rows = (await sess.execute(select(ws_trades))).fetchall()
            whales = (await sess.execute(select(whale_candidates))).mappings().all()
            assert len(ws_rows) == 1
            assert {w["address"] for w in whales} == {"0xbuyer1", "0xseller1"}
    finally:
        await db.close()
