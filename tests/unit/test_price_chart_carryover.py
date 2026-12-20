"""Regression tests for price chart fixes, 5Y ALL range, searchWidth, and CoinGecko 429 gating."""

import os
import sys
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

BACKEND_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "backend")
)
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)


def test_asset_to_coingecko_contains_required_chart_tokens():
    from services.pricing import ASSET_TO_COINGECKO

    expected = {
        "SURF": "flow-lending",
        "ZRO": "layerzero",
        "NIGHT": "midnight-3",
        "STRIKE": "strike-2",
        "HNT": "helium",
        "XER": "xerberus",
        "HYPE": "hyperliquid",
        "HOSKY": "hosky",
        "NMKR": "nft-maker",
        "ENA": "ethena",
        "EIGEN": "eigenlayer",
        "PENDLE": "pendle",
        "MORPHO": "morpho",
        "AERO": "aerodrome-finance",
    }
    for sym, slug in expected.items():
        assert ASSET_TO_COINGECKO.get(sym) == slug, f"{sym} expected {slug}, got {ASSET_TO_COINGECKO.get(sym)}"


@pytest.mark.asyncio
async def test_coingecko_fetch_does_not_retry_429_and_escalates_cooldown(monkeypatch):
    from services import pricing as pricing_mod

    svc = pricing_mod.PricingService()
    calls = []

    class FakeResp:
        def __init__(self, status_code, data=None, headers=None):
            self.status_code = status_code
            self._data = data if data is not None else []
            self.headers = headers or {}

        def json(self):
            return self._data

    class FakeClient:
        async def get(self, url, params=None, headers=None):
            calls.append(url)
            return FakeResp(429)

    async def fake_cg_headers():
        return {}

    monkeypatch.setattr(pricing_mod, "get_client", lambda *a, **kw: FakeClient())
    monkeypatch.setattr(svc, "_get_cg_headers", fake_cg_headers)

    await svc._fetch_from_coingecko(["BTC", "ETH"])
    assert len(calls) == 1
    assert svc._coingecko_429_streak == 1
    first_cooldown = svc._coingecko_cooldown_until
    assert first_cooldown is not None
    assert (first_cooldown - datetime.now()).total_seconds() >= 110

    # Immediate second call must skip CoinGecko completely during cooldown
    await svc._fetch_from_coingecko(["BTC", "ETH"])
    assert len(calls) == 1

    # Simulate cooldown expiry -> second 429 escalates to 300s
    svc._coingecko_cooldown_until = datetime.now() - timedelta(seconds=1)
    await svc._fetch_from_coingecko(["BTC"])
    assert len(calls) == 2
    assert svc._coingecko_429_streak == 2
    assert (svc._coingecko_cooldown_until - datetime.now()).total_seconds() >= 290

    # Simulate Retry-After header longer than default backoff step
    class FakeRespRetryAfter(FakeResp):
        def __init__(self):
            super().__init__(429, headers={"retry-after": "1200"})

    class FakeClientRA:
        async def get(self, url, params=None, headers=None):
            calls.append(url)
            return FakeRespRetryAfter()

    svc._coingecko_cooldown_until = datetime.now() - timedelta(seconds=1)
    monkeypatch.setattr(pricing_mod, "get_client", lambda *a, **kw: FakeClientRA())
    await svc._fetch_from_coingecko(["BTC"])
    assert len(calls) == 3
    assert (svc._coingecko_cooldown_until - datetime.now()).total_seconds() >= 1190


@pytest.mark.asyncio
async def test_mobile_chart_manual_stock_skips_coingecko(monkeypatch):
    import routers.mobile as mobile_mod
    import database as db_mod

    monkeypatch.setattr(mobile_mod, "get_cache", AsyncMock(return_value=None))
    monkeypatch.setattr(mobile_mod, "set_cache", AsyncMock(return_value=None))
    monkeypatch.setattr(
        db_mod,
        "get_manual_stock_by_symbol",
        AsyncMock(return_value={"symbol": "BITW", "asset_class": "etf"}),
    )
    bars = [
        {"trade_date": f"2026-12-0{i}", "open": 30.0, "high": 31.0, "low": 29.0, "close": 30.0 + i * 0.1, "volume": 100}
        for i in range(1, 7)
    ]
    monkeypatch.setattr(db_mod, "get_stock_price_history", AsyncMock(return_value=bars))
    cg_spy = AsyncMock(return_value=[[1700000000000, 1, 1, 1, 1]])
    monkeypatch.setattr(mobile_mod, "fetch_ohlcv_coingecko", cg_spy)
    monkeypatch.setattr(mobile_mod.pricing_service, "get_all_tracked_prices", AsyncMock(return_value={"BITW": {"usd": 30.6, "usd_24h_change": 1.2}}))

    res = await mobile_mod.get_mobile_price_chart(symbol="BITW", user_id=1, range="1y", interval=None)
    assert cg_spy.await_count == 0
    assert res["data_points"] == 6
    assert res["current_price"] == 30.6


@pytest.mark.asyncio
async def test_mobile_chart_manual_stock_skips_null_close_rows(monkeypatch):
    import routers.mobile as mobile_mod
    import database as db_mod

    monkeypatch.setattr(mobile_mod, "get_cache", AsyncMock(return_value=None))
    monkeypatch.setattr(mobile_mod, "set_cache", AsyncMock(return_value=None))
    monkeypatch.setattr(
        db_mod,
        "get_manual_stock_by_symbol",
        AsyncMock(return_value={"symbol": "BITW", "asset_class": "etf"}),
    )
    bars = [
        {"trade_date": "2026-11-24", "open": 30.0, "high": 31.0, "low": 29.0, "close": 30.2, "volume": 100.0},
        {"trade_date": "2026-11-25", "open": 30.2, "high": 30.8, "low": 29.9, "close": 30.5, "volume": 150.0},
        {"trade_date": "2026-11-26", "open": None, "high": None, "low": None, "close": None, "volume": None, "last_price": None},
        {"trade_date": "2026-11-27", "open": None, "high": None, "low": None, "close": None, "volume": None, "last_price": 30.7},
        {"trade_date": "2026-12-16", "open": None, "high": None, "low": None, "close": 30.1, "volume": None},
        {"trade_date": "2026-12-17", "open": 30.0, "high": 30.4, "low": 29.8, "close": 30.17, "volume": 200.0},
        {"trade_date": "2026-12-18", "open": 30.1, "high": 30.5, "low": 29.9, "close": 30.4, "volume": 210.0},
    ]
    monkeypatch.setattr(db_mod, "get_stock_price_history", AsyncMock(return_value=bars))
    cg_spy = AsyncMock(return_value=[[1700000000000, 1, 1, 1, 1]])
    monkeypatch.setattr(mobile_mod, "fetch_ohlcv_coingecko", cg_spy)
    monkeypatch.setattr(
        mobile_mod.pricing_service,
        "get_all_tracked_prices",
        AsyncMock(return_value={"BITW": {"usd": 30.4, "usd_24h_change": 0.7}}),
    )

    res = await mobile_mod.get_mobile_price_chart(symbol="BITW", user_id=1, range="1y", interval=None)
    assert cg_spy.await_count == 0
    assert res["data_points"] == 6
    assert [p["close"] for p in res["ohlcv_data"]] == [30.2, 30.5, 30.7, 30.1, 30.17, 30.4]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rng,expected_params",
    [
        ("1d", {"span": 48, "period": "30m", "searchWidth": 1800}),
        ("7d", {"span": 84, "period": "2h", "searchWidth": 7200}),
        ("all", {"span": 240, "period": "3d"}),
    ],
)
async def test_mobile_chart_defillama_searchwidth_and_5y_all(monkeypatch, rng, expected_params):
    import routers.mobile as mobile_mod
    import database as db_mod

    monkeypatch.setattr(mobile_mod, "get_cache", AsyncMock(return_value=None))
    monkeypatch.setattr(mobile_mod, "set_cache", AsyncMock(return_value=None))
    monkeypatch.setattr(db_mod, "get_manual_stock_by_symbol", AsyncMock(return_value=None))
    cg_spy = AsyncMock(return_value=None)
    monkeypatch.setattr(mobile_mod, "fetch_ohlcv_coingecko", cg_spy)
    monkeypatch.setattr(mobile_mod.pricing_service, "get_all_tracked_prices", AsyncMock(return_value={"SURF": {"usd": 0.061, "usd_24h_change": 0.5}}))

    captured = []

    class FakeResp:
        status_code = 200

        def json(self):
            return {
                "coins": {
                    "coingecko:flow-lending": {
                        "prices": [
                            {"timestamp": 1700000000, "price": 0.05},
                            {"timestamp": 1700086400, "price": 0.061},
                        ]
                    }
                }
            }

    class FakeClient:
        async def get(self, url, params=None):
            captured.append((url, params))
            return FakeResp()

    monkeypatch.setattr(mobile_mod, "get_client", lambda *a, **kw: FakeClient())

    res = await mobile_mod.get_mobile_price_chart(symbol="SURF", user_id=1, range=rng, interval=None)
    assert res["data_points"] == 2
    assert captured[0][0] == "https://coins.llama.fi/chart/coingecko:flow-lending"
    assert captured[0][1] == expected_params
    if rng == "all":
        assert cg_spy.await_count == 0


@pytest.mark.asyncio
async def test_mobile_chart_falls_back_to_cardano_unit_key(monkeypatch):
    import routers.mobile as mobile_mod
    import database as db_mod
    from services.pricing import CARDANO_TOKEN_POLICIES

    monkeypatch.setattr(mobile_mod, "get_cache", AsyncMock(return_value=None))
    monkeypatch.setattr(mobile_mod, "set_cache", AsyncMock(return_value=None))
    monkeypatch.setattr(db_mod, "get_manual_stock_by_symbol", AsyncMock(return_value=None))
    monkeypatch.setattr(mobile_mod, "fetch_ohlcv_coingecko", AsyncMock(return_value=None))
    monkeypatch.setattr(mobile_mod.pricing_service, "get_all_tracked_prices", AsyncMock(return_value={"BOOK": {"usd": 0.00023, "usd_24h_change": 0}}))
    monkeypatch.setattr("services.pricing.resolve_coingecko_id", AsyncMock(return_value="book-io"))

    pol, hx = CARDANO_TOKEN_POLICIES["BOOK"]
    unit_key = f"cardano:{pol}{hx}"
    requested_urls = []

    class FakeResp:
        def __init__(self, payload):
            self.status_code = 200
            self._payload = payload

        def json(self):
            return self._payload

    class FakeClient:
        async def get(self, url, params=None):
            requested_urls.append(url)
            if url.endswith(unit_key):
                return FakeResp({
                    "coins": {
                        unit_key: {
                            "prices": [
                                {"timestamp": 1700000000, "price": 0.00020},
                                {"timestamp": 1700086400, "price": 0.00023},
                            ]
                        }
                    }
                })
            return FakeResp({"coins": {}})

    monkeypatch.setattr(mobile_mod, "get_client", lambda *a, **kw: FakeClient())

    res = await mobile_mod.get_mobile_price_chart(symbol="BOOK", user_id=1, range="1y", interval=None)
    assert res["data_points"] == 2
    assert any(u.endswith("coingecko:book-io") for u in requested_urls)
    assert any(u.endswith(unit_key) for u in requested_urls)
