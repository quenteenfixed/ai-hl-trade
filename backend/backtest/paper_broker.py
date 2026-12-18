from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import delete

from backend.core.models import Signal
from backend.data.db import (
    DatabaseManager,
    paper_equity_curve,
    paper_orders,
    paper_positions,
)


@dataclass
class L2FillResult:
    """Result of walking an L2 orderbook."""

    filled_size: float
    filled_notional_usd: float
    avg_fill_px: float
    best_px: float
    slippage_pct: float
    fully_filled: bool


@dataclass
class PaperPosition:
    """Active paper trading position."""

    strategy_id: str
    coin: str
    dex: str
    market_type: Literal["perp", "hip3", "spot"]
    side: Literal["long", "short"]
    size: float  # always positive
    entry_px: float
    mark_px: float
    stop_loss_px: float | None = None
    take_profit_px: float | None = None
    unrealized_pnl_usd: float = 0.0
    accumulated_funding_usd: float = 0.0
    opened_at_ms: int = 0
    updated_at_ms: int = 0


def _parse_l2_levels(raw_levels: list[Any]) -> list[tuple[float, float]]:
    parsed: list[tuple[float, float]] = []
    for lvl in raw_levels:
        if isinstance(lvl, dict):
            px = float(lvl.get("px", 0.0))
            sz = float(lvl.get("sz", 0.0))
        elif isinstance(lvl, (list, tuple)) and len(lvl) >= 2:
            px = float(lvl[0])
            sz = float(lvl[1])
        else:
            continue
        if px > 0 and sz > 0:
            parsed.append((px, sz))
    return parsed


def simulate_l2_fill(
    l2_book: dict[str, Any],
    side: Literal["buy", "sell"],
    target_notional_usd: float | None = None,
    target_size: float | None = None,
) -> L2FillResult:
    """Simulate market impact by walking real L2Book depth levels.

    Never uses midPx. Walks `asks` ascending for buys and `bids` descending for sells.
    """
    levels = l2_book.get("levels", [])
    if not isinstance(levels, list) or len(levels) < 2:
        raise ValueError("Invalid or empty L2 book structure")

    raw_side = levels[1] if side == "buy" else levels[0]
    book_levels = _parse_l2_levels(raw_side)
    if not book_levels:
        raise ValueError(f"No liquidity on {'ask' if side == 'buy' else 'bid'} side")

    book_levels.sort(key=lambda x: x[0], reverse=(side == "sell"))
    best_px = book_levels[0][0]

    if target_size is not None and target_size > 0:
        remaining_sz = target_size
        filled_sz = 0.0
        filled_ntl = 0.0
        for px, sz in book_levels:
            take = min(remaining_sz, sz)
            filled_sz += take
            filled_ntl += take * px
            remaining_sz -= take
            if remaining_sz <= 1e-12:
                break
        avg_px = (filled_ntl / filled_sz) if filled_sz > 0 else best_px
        slip = abs(avg_px - best_px) / best_px if best_px > 0 else 0.0
        return L2FillResult(
            filled_size=filled_sz,
            filled_notional_usd=filled_ntl,
            avg_fill_px=avg_px,
            best_px=best_px,
            slippage_pct=slip,
            fully_filled=remaining_sz <= 1e-9,
        )

    if target_notional_usd is None or target_notional_usd <= 0:
        raise ValueError("Either target_notional_usd or target_size must be positive")

    remaining_ntl = target_notional_usd
    filled_sz = 0.0
    filled_ntl = 0.0
    for px, sz in book_levels:
        lvl_ntl = px * sz
        if lvl_ntl >= remaining_ntl:
            take_sz = remaining_ntl / px
            filled_sz += take_sz
            filled_ntl += remaining_ntl
            remaining_ntl = 0.0
            break
        else:
            filled_sz += sz
            filled_ntl += lvl_ntl
            remaining_ntl -= lvl_ntl

    avg_px = (filled_ntl / filled_sz) if filled_sz > 0 else best_px
    slip = abs(avg_px - best_px) / best_px if best_px > 0 else 0.0
    return L2FillResult(
        filled_size=filled_sz,
        filled_notional_usd=filled_ntl,
        avg_fill_px=avg_px,
        best_px=best_px,
        slippage_pct=slip,
        fully_filled=remaining_ntl <= 1e-6,
    )


class PaperBroker:
    """Real-time paper trading broker executing against live L2Book depth."""

    def __init__(
        self,
        initial_cash_usd: float = 10_000.0,
        taker_fee_rate: float = 0.00035,
        maker_fee_rate: float = 0.0001,
        db: DatabaseManager | None = None,
    ) -> None:
        self.initial_cash_usd = initial_cash_usd
        self.cash_balance_usd = initial_cash_usd
        self.taker_fee_rate = taker_fee_rate
        self.maker_fee_rate = maker_fee_rate
        self.db = db
        self.positions: dict[tuple[str, str, str], PaperPosition] = {}

    @property
    def total_unrealized_pnl(self) -> float:
        return sum(p.unrealized_pnl_usd for p in self.positions.values())

    @property
    def total_equity_usd(self) -> float:
        return self.cash_balance_usd + self.total_unrealized_pnl

    async def execute_signal(
        self,
        signal: Signal,
        l2_book: dict[str, Any],
        ts_ms: int | None = None,
    ) -> L2FillResult | None:
        """Execute a Signal against real L2Book depth and persist order/position."""
        now_ms = ts_ms or int(time.time() * 1000)
        key = (signal.strategy_id, signal.coin, signal.dex)
        existing = self.positions.get(key)

        if signal.direction == "close":
            if existing is None:
                return None
            close_side: Literal["buy", "sell"] = "sell" if existing.side == "long" else "buy"
            fill = simulate_l2_fill(l2_book, side=close_side, target_size=existing.size)
            fee_usd = fill.filled_notional_usd * self.taker_fee_rate
            if existing.side == "long":
                realized_pnl = (fill.avg_fill_px - existing.entry_px) * fill.filled_size
            else:
                realized_pnl = (existing.entry_px - fill.avg_fill_px) * fill.filled_size

            self.cash_balance_usd += realized_pnl - fee_usd
            remaining_sz = max(0.0, existing.size - fill.filled_size)
            if remaining_sz <= 1e-9:
                del self.positions[key]
                await self._delete_position_db(key)
            else:
                existing.size = remaining_sz
                existing.mark_px = fill.avg_fill_px
                existing.updated_at_ms = now_ms
                await self._upsert_position_db(existing)

            await self._record_order_db(
                cloid=f"{signal.signal_id}-{uuid.uuid4().hex[:8]}",
                signal=signal,
                side=close_side,
                requested_notional=fill.filled_size * fill.avg_fill_px,
                fill=fill,
                fee_usd=fee_usd,
                realized_pnl=realized_pnl,
                reduce_only=True,
                ts_ms=now_ms,
            )
            return fill

        # Open or add to position
        if signal.target_notional_usd <= 0:
            return None

        order_side: Literal["buy", "sell"] = "buy" if signal.direction == "long" else "sell"
        fill = simulate_l2_fill(
            l2_book, side=order_side, target_notional_usd=signal.target_notional_usd
        )
        if fill.filled_size <= 0:
            return None

        fee_usd = fill.filled_notional_usd * self.taker_fee_rate
        self.cash_balance_usd -= fee_usd
        realized_pnl = 0.0

        if existing is None:
            pos = PaperPosition(
                strategy_id=signal.strategy_id,
                coin=signal.coin,
                dex=signal.dex,
                market_type=signal.market_type,
                side="long" if signal.direction == "long" else "short",
                size=fill.filled_size,
                entry_px=fill.avg_fill_px,
                mark_px=fill.avg_fill_px,
                stop_loss_px=signal.stop_loss_px,
                take_profit_px=signal.take_profit_px,
                unrealized_pnl_usd=0.0,
                opened_at_ms=now_ms,
                updated_at_ms=now_ms,
            )
            self.positions[key] = pos
            await self._upsert_position_db(pos)
        elif existing.side == signal.direction:
            total_sz = existing.size + fill.filled_size
            existing.entry_px = (
                (existing.entry_px * existing.size + fill.filled_notional_usd) / total_sz
            )
            existing.size = total_sz
            existing.mark_px = fill.avg_fill_px
            if signal.stop_loss_px is not None:
                existing.stop_loss_px = signal.stop_loss_px
            if signal.take_profit_px is not None:
                existing.take_profit_px = signal.take_profit_px
            existing.updated_at_ms = now_ms
            await self._upsert_position_db(existing)
        else:
            # Reducing / reversing opposite position
            close_sz = min(existing.size, fill.filled_size)
            if existing.side == "long":
                realized_pnl = (fill.avg_fill_px - existing.entry_px) * close_sz
            else:
                realized_pnl = (existing.entry_px - fill.avg_fill_px) * close_sz
            self.cash_balance_usd += realized_pnl

            if fill.filled_size >= existing.size - 1e-9:
                rem_sz = fill.filled_size - existing.size
                if rem_sz > 1e-9:
                    pos = PaperPosition(
                        strategy_id=signal.strategy_id,
                        coin=signal.coin,
                        dex=signal.dex,
                        market_type=signal.market_type,
                        side="long" if signal.direction == "long" else "short",
                        size=rem_sz,
                        entry_px=fill.avg_fill_px,
                        mark_px=fill.avg_fill_px,
                        stop_loss_px=signal.stop_loss_px,
                        take_profit_px=signal.take_profit_px,
                        opened_at_ms=now_ms,
                        updated_at_ms=now_ms,
                    )
                    self.positions[key] = pos
                    await self._upsert_position_db(pos)
                else:
                    del self.positions[key]
                    await self._delete_position_db(key)
            else:
                existing.size -= close_sz
                existing.mark_px = fill.avg_fill_px
                existing.updated_at_ms = now_ms
                await self._upsert_position_db(existing)

        await self._record_order_db(
            cloid=f"{signal.signal_id}-{uuid.uuid4().hex[:8]}",
            signal=signal,
            side=order_side,
            requested_notional=signal.target_notional_usd,
            fill=fill,
            fee_usd=fee_usd,
            realized_pnl=realized_pnl,
            reduce_only=False,
            ts_ms=now_ms,
        )
        return fill

    async def apply_hourly_funding(
        self,
        coin: str,
        funding_rate_1h: float,
        mark_px: float,
        dex: str = "",
    ) -> float:
        """Apply 1h funding to all open perp/hip3 positions in `coin`."""
        total_funding = 0.0
        for (_sid, p_coin, p_dex), pos in self.positions.items():
            if p_coin != coin or p_dex != dex or pos.market_type == "spot":
                continue
            notional = pos.size * mark_px
            # Positive funding: longs pay, shorts receive
            payment = -notional * funding_rate_1h if pos.side == "long" else notional * funding_rate_1h
            self.cash_balance_usd += payment
            pos.accumulated_funding_usd += payment
            total_funding += payment
            await self._upsert_position_db(pos)
        return total_funding

    async def mark_to_market(
        self,
        mark_prices: dict[str, float],
        ts_ms: int | None = None,
    ) -> float:
        """Update unrealized PnL from latest mark prices and persist equity curve point."""
        now_ms = ts_ms or int(time.time() * 1000)
        for (_sid, coin, _dex), pos in self.positions.items():
            px = mark_prices.get(coin)
            if px is None or px <= 0:
                continue
            pos.mark_px = px
            if pos.side == "long":
                pos.unrealized_pnl_usd = (px - pos.entry_px) * pos.size
            else:
                pos.unrealized_pnl_usd = (pos.entry_px - px) * pos.size
            pos.updated_at_ms = now_ms

        eq = self.total_equity_usd
        if self.db is not None:
            async with self.db.session() as sess:
                await sess.execute(
                    paper_equity_curve.insert().values(
                        ts_ms=now_ms,
                        cash_balance_usd=self.cash_balance_usd,
                        unrealized_pnl_usd=self.total_unrealized_pnl,
                        total_equity_usd=eq,
                    )
                )
                await sess.commit()
        return eq

    async def _record_order_db(
        self,
        cloid: str,
        signal: Signal,
        side: str,
        requested_notional: float,
        fill: L2FillResult,
        fee_usd: float,
        realized_pnl: float,
        reduce_only: bool,
        ts_ms: int,
    ) -> None:
        if self.db is None:
            return
        async with self.db.session() as sess:
            await sess.execute(
                paper_orders.insert().values(
                    cloid=cloid,
                    strategy_id=signal.strategy_id,
                    coin=signal.coin,
                    dex=signal.dex,
                    market_type=signal.market_type,
                    side=side,
                    requested_notional_usd=requested_notional,
                    filled_size=fill.filled_size,
                    fill_px=fill.avg_fill_px,
                    best_px=fill.best_px,
                    slippage_pct=fill.slippage_pct,
                    fee_usd=fee_usd,
                    realized_pnl_usd=realized_pnl,
                    reduce_only=reduce_only,
                    created_at_ms=ts_ms,
                )
            )
            await sess.commit()

    async def _upsert_position_db(self, pos: PaperPosition) -> None:
        if self.db is None:
            return
        await self.db.upsert_rows(
            paper_positions,
            [
                {
                    "strategy_id": pos.strategy_id,
                    "coin": pos.coin,
                    "dex": pos.dex,
                    "market_type": pos.market_type,
                    "side": pos.side,
                    "size": pos.size,
                    "entry_px": pos.entry_px,
                    "mark_px": pos.mark_px,
                    "stop_loss_px": pos.stop_loss_px,
                    "take_profit_px": pos.take_profit_px,
                    "unrealized_pnl_usd": pos.unrealized_pnl_usd,
                    "accumulated_funding_usd": pos.accumulated_funding_usd,
                    "opened_at_ms": pos.opened_at_ms,
                    "updated_at_ms": pos.updated_at_ms,
                }
            ],
            conflict_cols=["strategy_id", "coin", "dex"],
            update_cols=[
                "side",
                "size",
                "entry_px",
                "mark_px",
                "stop_loss_px",
                "take_profit_px",
                "unrealized_pnl_usd",
                "accumulated_funding_usd",
                "updated_at_ms",
            ],
        )

    async def _delete_position_db(self, key: tuple[str, str, str]) -> None:
        if self.db is None:
            return
        sid, coin, dex = key
        async with self.db.session() as sess:
            await sess.execute(
                delete(paper_positions).where(
                    paper_positions.c.strategy_id == sid,
                    paper_positions.c.coin == coin,
                    paper_positions.c.dex == dex,
                )
            )
            await sess.commit()
