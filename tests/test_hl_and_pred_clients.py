from __future__ import annotations

import httpx
import pytest
import respx

from backend.core.rate_limiter import WeightRateLimiter
from backend.data.hl_client import HyperliquidClient
from backend.data.pred_client import PredictionMarketClient


@pytest.mark.asyncio
@respx.mock
async def test_hl_client_hip3_and_spot_resolution() -> None:
    info_url = "https://api.hyperliquid.xyz/info"

    def route_info(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content.decode())
        req_type = body.get("type")
        dex = body.get("dex", "")

        if req_type == "perpDexs":
            return httpx.Response(200, json=[None, {"name": "xyz"}])

        if req_type == "metaAndAssetCtxs" and dex == "":
            return httpx.Response(
                200,
                json=[
                    {"universe": [{"name": "BTC", "szDecimals": 5}]},
                    [
                        {
                            "markPx": "95000.0",
                            "oraclePx": "94950.0",
                            "midPx": "94990.0",
                            "funding": "0.0000125",
                            "openInterest": "1000.0",
                            "dayNtlVlm": "500000000.0",
                        }
                    ],
                ],
            )

        if req_type == "metaAndAssetCtxs" and dex == "xyz":
            return httpx.Response(
                200,
                json=[
                    {
                        "universe": [
                            {"name": "SP500", "szDecimals": 2},
                            {"name": "xyz:XYZ100", "szDecimals": 2},
                        ]
                    },
                    [
                        {
                            "markPx": "6050.0",
                            "oraclePx": "6000.0",
                            "midPx": "6049.0",
                            "funding": "0.00001",
                            "openInterest": "200.0",
                            "dayNtlVlm": "1200000.0",
                        },
                        {
                            "markPx": "21000.0",
                            "oraclePx": "21000.0",
                            "midPx": "21000.0",
                            "funding": "0.0",
                            "openInterest": "50.0",
                            "dayNtlVlm": "500000.0",
                        },
                    ],
                ],
            )

        if req_type == "spotMetaAndAssetCtxs":
            return httpx.Response(
                200,
                json=[
                    {
                        "tokens": [
                            {"index": 0, "name": "USDC"},
                            {"index": 150, "name": "HYPE"},
                        ],
                        "universe": [{"index": 107, "name": "@107", "tokens": [150, 0]}],
                    },
                    [{"coin": "@107", "markPx": "25.5", "midPx": "25.4"}],
                ],
            )

        if req_type == "userNonFundingLedgerUpdates":
            return httpx.Response(
                200,
                json=[
                    {
                        "time": 1700000000000,
                        "hash": "0xabc",
                        "delta": {"type": "accountClassTransfer", "usdc": "5000.0", "toPerp": True},
                    },
                    {
                        "time": 1700000005000,
                        "hash": "0xdef",
                        "delta": {"type": "deposit", "usdc": "10000.0"},
                    },
                ],
            )

        return httpx.Response(200, json={})

    respx.post(info_url).mock(side_effect=route_info)

    async with httpx.AsyncClient() as http:
        client = HyperliquidClient(
            api_url="https://api.hyperliquid.xyz",
            rate_limiter=WeightRateLimiter(1200),
            http_client=http,
        )
        markets = await client.get_all_perp_markets()
        coins = {m.coin: m for m in markets}

        assert "BTC" in coins
        assert coins["BTC"].market_type == "perp"
        assert coins["BTC"].funding_annualized == pytest.approx(0.0000125 * 24 * 365)

        assert "xyz:SP500" in coins
        assert coins["xyz:SP500"].market_type == "hip3"
        assert coins["xyz:SP500"].dex == "xyz"
        assert coins["xyz:SP500"].basis_rate == pytest.approx((6050.0 - 6000.0) / 6000.0)
        assert "xyz:XYZ100" in coins

        pairs, price_map = await client.get_spot_markets()
        assert len(pairs) == 1
        assert pairs[0].pair_name == "HYPE/USDC"
        assert pairs[0].raw_name == "@107"
        assert price_map["HYPE"] == pytest.approx(25.5)
        assert price_map["@107"] == pytest.approx(25.5)
        assert price_map["USDC"] == 1.0

        ledger = await client.get_user_non_funding_ledger_updates("0x123", 0)
        assert len(ledger) == 2
        assert ledger[0].delta_type == "accountClassTransfer"
        assert ledger[0].is_external_flow is False
        assert ledger[1].delta_type == "deposit"
        assert ledger[1].is_external_flow is True


@pytest.mark.asyncio
@respx.mock
async def test_prediction_market_client_polymarket_and_kalshi() -> None:
    respx.get("https://gamma-api.polymarket.com/markets").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "id": "poly-1",
                    "question": "Fed rate cut in Jan?",
                    "outcomePrices": '["0.72", "0.28"]',
                    "volume24hr": "150000.5",
                }
            ],
        )
    )
    respx.get("https://api.elections.kalshi.com/trade-api/v2/markets").mock(
        return_value=httpx.Response(
            200,
            json={
                "markets": [
                    {
                        "ticker": "KXBTC-100K",
                        "title": "BTC above 100k?",
                        "volume_24h_fp": "0",
                        "last_price_dollars": "0.10",
                        "yes_bid_dollars": "0.40",
                        "yes_ask_dollars": "0.44",
                    },
                    {
                        "ticker": "KXCPI-HOT",
                        "title": "CPI > 3.0%?",
                        "volume_24h_fp": "2500.0",
                        "last_price_dollars": "0.61",
                        "yes_bid_dollars": "0.60",
                        "yes_ask_dollars": "0.62",
                    },
                ]
            },
        )
    )

    async with httpx.AsyncClient() as http:
        pred = PredictionMarketClient(http_client=http)
        poly = await pred.fetch_polymarket_markets()
        kalshi = await pred.fetch_kalshi_markets()

    assert len(poly) == 1
    assert poly[0].yes_prob == pytest.approx(0.72)
    assert poly[0].no_prob == pytest.approx(0.28)

    assert len(kalshi) == 2
    # Zero volume -> uses bid/ask midpoint (0.40 + 0.44)/2 = 0.42
    assert kalshi[0].yes_prob == pytest.approx(0.42)
    # Non-zero volume -> uses last_price_dollars = 0.61
    assert kalshi[1].yes_prob == pytest.approx(0.61)
