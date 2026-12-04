"""
Tests for the WQ-0382 stock engine (manual stock/ETF tracking, keyless feed).

Offline by construction: every provider call is monkeypatched against canned
payloads captured live from CNBC/Nasdaq on 2026-10-20 (BITW GBTC NVDA PLTR
assessment -- payloads trimmed, shapes verbatim). The DB side runs against a
real temporary SQLite file so the manual_stocks upsert, the price-write
never-zero rule, the history COALESCE merge, and the scheduler lock are all
genuinely exercised.
"""

import asyncio
import os
import sqlite3
import sys
from datetime import datetime

import pytest

BACKEND_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "backend")
)
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import database  # noqa: E402
import services.stock_data as stock_data_module  # noqa: E402
from services.stock_data import (  # noqa: E402
    StockDataService, normalize_symbol, _to_float)
from services.stock_scheduler import parse_refresh_times  # noqa: E402
import routers.stocks as stocks_router  # noqa: E402

USER_ID = 1

# ---------------------------------------------------------------------------
# Canned payloads (captured live 2026-10-20, shapes verbatim)
# ---------------------------------------------------------------------------

SEC_EDGAR_PAYLOAD = {
    "fields": ["cik", "name", "ticker", "exchange"],
    "data": [
        [1045810, "NVIDIA Corporation", "NVDA", "NASDAQ"],
        [1588489, "Grayscale Bitcoin Trust ETF", "GBTC", "NYSE Arca"],
    ],
}

FINNHUB_QUOTES = {
    "NVDA": {"c": 216.47, "pc": 217.09, "d": -0.62, "dp": -0.29},
    "BITW": {"c": 53.13, "pc": 52.47, "d": 0.66, "dp": 1.25},
}

TWELVEDATA_QUOTES = {
    "GBTC": {
        "symbol": "GBTC",
        "name": "Grayscale Bitcoin Trust ETF",
        "exchange": "NYSE Arca",
        "close": "63.70",
        "previous_close": "63.14",
        "change": "0.56",
        "percent_change": "0.89",
        "is_market_open": False,
        "datetime": "2026-10-20",
    }
}

TWELVEDATA_HIST_PAYLOAD = {
    "values": [
        {"datetime": "2026-10-20", "close": "216.47", "volume": "79609080",
         "open": "215.98", "high": "218.46", "low": "212.77"},
        {"datetime": "2026-10-19", "close": "217.09", "volume": "98684720",
         "open": "218.095", "high": "219.62", "low": "214.70"},
    ]
}


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class FakeClient:
    """Routes SEC EDGAR + personal BYOK endpoints; records calls."""
    def __init__(self):
        self.calls = []

    async def get(self, url, params=None, **kw):
        self.calls.append((url, params))
        if "sec.gov/files/company_tickers_exchange.json" in url:
            return FakeResponse(200, SEC_EDGAR_PAYLOAD)
        if "finnhub.io/api/v1/quote" in url:
            sym = (params or {}).get("symbol")
            if sym in FINNHUB_QUOTES:
                return FakeResponse(200, FINNHUB_QUOTES[sym])
            return FakeResponse(200, {"c": 0})
        if "api.twelvedata.com/quote" in url:
            sym = (params or {}).get("symbol")
            if sym in TWELVEDATA_QUOTES:
                return FakeResponse(200, TWELVEDATA_QUOTES[sym])
            return FakeResponse(404, {})
        if "api.twelvedata.com/time_series" in url:
            return FakeResponse(200, TWELVEDATA_HIST_PAYLOAD)
        return FakeResponse(404, {})


# ---------------------------------------------------------------------------
# DB fixture: real temp SQLite with just the stock engine's tables + locks
# ---------------------------------------------------------------------------

def _make_stock_db(tmp_path):
    db_path = str(tmp_path / "test_stocks.db")
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE manual_stocks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            symbol TEXT NOT NULL,
            name TEXT,
            quantity REAL NOT NULL,
            cost_basis REAL,
            asset_class TEXT DEFAULT 'stock',
            price_usd REAL,
            prev_close_usd REAL,
            change_pct REAL,
            price_source TEXT,
            last_price_update TIMESTAMP,
            include_in_total INTEGER DEFAULT 1,
            description TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(user_id, symbol)
        )
    """)
    conn.execute("""
        CREATE TABLE stock_price_history (
            symbol TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            open REAL, high REAL, low REAL, close REAL, volume REAL,
            last_price REAL,
            source TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (symbol, trade_date)
        )
    """)
    conn.execute("""
        CREATE TABLE cache (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            key TEXT NOT NULL,
            value TEXT NOT NULL,
            expires_at TIMESTAMP NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE scheduler_locks (
            lock_name TEXT PRIMARY KEY,
            holder TEXT NOT NULL,
            acquired_at TIMESTAMP NOT NULL,
            expires_at TIMESTAMP NOT NULL
        )
    """)
    conn.commit()
    conn.close()
    return db_path


@pytest.fixture
def stock_db(tmp_path, monkeypatch):
    db_path = _make_stock_db(tmp_path)
    monkeypatch.setattr(database, "DATABASE_PATH", db_path)
    return db_path


@pytest.fixture
def fake_feed(monkeypatch):
    """No test may touch the real network; seeds opt-in BYOK test keys."""
    client = FakeClient()
    monkeypatch.setattr(stock_data_module, "get_client",
                        lambda *a, **k: client)
    async def _fake_key(provider):
        return {"finnhub": "fh-test", "twelvedata": "td-test"}.get(provider)
    monkeypatch.setattr(stock_data_module, "get_api_key", _fake_key)
    return client


# ---------------------------------------------------------------------------
# Pure parsers
# ---------------------------------------------------------------------------

def test_to_float_handles_market_strings():
    assert _to_float("$216.47") == 216.47
    assert _to_float("79,609,080") == 79609080.0
    assert _to_float("+1.25%") == 1.25
    assert _to_float("N/A") is None
    assert _to_float(None) is None
    assert _to_float("") is None
    assert _to_float(53.13) == 53.13


def test_normalize_symbol():
    assert normalize_symbol(" nvda ") == "NVDA"
    assert normalize_symbol("BRK.B") == "BRK.B"
    assert normalize_symbol("") is None
    assert normalize_symbol("1NVDA") is None
    assert normalize_symbol("NOPE;DROP TABLE") is None
    assert normalize_symbol("TOOLONGSYMBOL123") is None


def test_no_byok_key_makes_zero_quote_calls_and_sec_edgar_validates(stock_db, monkeypatch):
    client = FakeClient()
    monkeypatch.setattr(stock_data_module, "get_client", lambda *a, **k: client)
    async def _no_key(_provider):
        return None
    monkeypatch.setattr(stock_data_module, "get_api_key", _no_key)
    for k in ("FINNHUB_API_KEY", "TWELVEDATA_API_KEY", "TIINGO_API_KEY", "ALPHAVANTAGE_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    svc = StockDataService()
    assert asyncio.run(svc.get_quotes(["NVDA"], use_cache=False)) == {}
    meta = asyncio.run(svc.lookup_public_ticker("brk-b"))
    assert meta is None  # not in minimal canned SEC payload
    nvda_meta = asyncio.run(svc.lookup_public_ticker("nvda"))
    assert nvda_meta["symbol"] == "NVDA" and nvda_meta["source"] == "sec-edgar"


# ---------------------------------------------------------------------------
# Feed parsing (Personal BYOK + SEC EDGAR)
# ---------------------------------------------------------------------------

def test_byok_finnhub_parse_skips_bad_symbols(stock_db, fake_feed):
    svc = StockDataService()
    quotes = asyncio.run(svc.get_quotes(
        ["NVDA", "BITW", "BADSYM", "TOOLONGSYMBOL123"], use_cache=False))
    assert set(quotes) == {"NVDA", "BITW"}
    nvda = quotes["NVDA"]
    assert nvda["price_usd"] == 216.47
    assert nvda["prev_close_usd"] == 217.09
    assert nvda["change_pct"] == -0.29
    assert nvda["source"] == "finnhub-byok"
    bitw = quotes["BITW"]
    assert bitw["asset_class"] == "etf"
    assert bitw["change_pct"] == 1.25


def test_byok_twelvedata_fallback_for_missing(stock_db, fake_feed):
    svc = StockDataService()
    quotes = asyncio.run(svc.get_quotes(["NVDA", "GBTC"], use_cache=False))
    assert quotes["GBTC"]["price_usd"] == 63.70
    assert quotes["GBTC"]["source"] == "twelvedata-byok"
    assert quotes["GBTC"]["asset_class"] == "etf"


def test_history_parse(stock_db, fake_feed):
    svc = StockDataService()
    bars = asyncio.run(svc.get_history("NVDA", "2026-10-01", "2026-10-20",
                                       use_cache=False))
    assert len(bars) == 2
    assert bars[0]["date"] == "2026-10-19"
    assert bars[1]["date"] == "2026-10-20"
    assert bars[1]["close"] == 216.47
    assert bars[1]["volume"] == 79609080.0


def test_feed_total_failure_returns_empty(stock_db, monkeypatch):
    class Boom:
        async def get(self, *a, **k):
            raise RuntimeError("network down")
    monkeypatch.setattr(stock_data_module, "get_client", lambda *a, **k: Boom())
    svc = StockDataService()
    assert asyncio.run(svc.get_quotes(["NVDA"], use_cache=False)) == {}


# ---------------------------------------------------------------------------
# DB layer
# ---------------------------------------------------------------------------

def test_manual_stock_crud_roundtrip(stock_db):
    async def scenario():
        sid = await database.add_manual_stock(
            {"symbol": "nvda", "quantity": 10, "cost_basis": 150.0,
             "price_usd": 216.47, "price_source": "cnbc",
             "description": "Fidelity"}, USER_ID)
        row = await database.get_manual_stock_by_id(sid, USER_ID)
        assert row["symbol"] == "NVDA"
        assert row["price_usd"] == 216.47
        assert row["last_price_update"] is not None
        assert row["description"] == "Fidelity"

        # same symbol again: quantity replaces, price survives
        sid2 = await database.add_manual_stock(
            {"symbol": "NVDA", "quantity": 12}, USER_ID)
        row = await database.get_manual_stock_by_id(sid2, USER_ID)
        assert row["quantity"] == 12 and row["price_usd"] == 216.47
        assert row["description"] == "Fidelity"  # COALESCE keeps the note
        assert len(await database.get_all_manual_stocks(USER_ID)) == 1

        await database.update_manual_stock(sid, {"quantity": 7, "bogus": 1},
                                           USER_ID)
        row = await database.get_manual_stock_by_id(sid, USER_ID)
        assert row["quantity"] == 7

        # WQ-0384 edit path: description updates and can be cleared to NULL
        await database.update_manual_stock(sid, {"description": "Wells Fargo"},
                                           USER_ID)
        row = await database.get_manual_stock_by_id(sid, USER_ID)
        assert row["description"] == "Wells Fargo"
        await database.update_manual_stock(sid, {"description": None}, USER_ID)
        row = await database.get_manual_stock_by_id(sid, USER_ID)
        assert row["description"] is None

        # user scoping: another user cannot see/touch it
        assert await database.get_manual_stock_by_id(sid, 999) is None
        await database.delete_manual_stock(sid, 999)
        assert await database.get_manual_stock_by_id(sid, USER_ID) is not None
        await database.delete_manual_stock(sid, USER_ID)
        assert await database.get_all_manual_stocks(USER_ID) == []
    asyncio.run(scenario())


def test_apply_stock_prices_never_zeroes(stock_db):
    async def scenario():
        await database.add_manual_stock(
            {"symbol": "NVDA", "quantity": 1, "price_usd": 200.0,
             "price_source": "cnbc"}, USER_ID)
        await database.add_manual_stock(
            {"symbol": "PLTR", "quantity": 1, "price_usd": 180.0,
             "price_source": "cnbc"}, USER_ID)
        # Engine priced only NVDA this cycle.
        await database.apply_stock_prices({"NVDA": {
            "price_usd": 216.47, "prev_close_usd": 217.09,
            "change_pct": -0.29, "source": "cnbc"}})
        nvda = await database.get_manual_stock_by_symbol("NVDA", USER_ID)
        pltr = await database.get_manual_stock_by_symbol("PLTR", USER_ID)
        assert nvda["price_usd"] == 216.47
        assert nvda["last_price_update"] is not None
        assert pltr["price_usd"] == 180.0          # untouched, not zeroed
    asyncio.run(scenario())


def test_tracked_symbols_etf_class_wins(stock_db):
    async def scenario():
        await database.add_manual_stock({"symbol": "BITW", "quantity": 1,
                                         "asset_class": "stock"}, USER_ID)
        await database.add_manual_stock({"symbol": "BITW", "quantity": 2,
                                         "asset_class": "etf"}, 2)
        await database.add_manual_stock({"symbol": "NVDA", "quantity": 1},
                                        USER_ID)
        tracked = await database.get_tracked_stock_symbols()
        assert tracked == [{"symbol": "BITW", "asset_class": "etf"},
                           {"symbol": "NVDA", "asset_class": "stock"}]
    asyncio.run(scenario())


def test_history_upsert_coalesce_and_order(stock_db):
    async def scenario():
        # intraday observation: last_price only
        await database.upsert_stock_price_history(
            "NVDA", "2026-10-20", {"last_price": 215.0}, source="cnbc")
        # close run: full OHLC lands, must not wipe last_price
        await database.upsert_stock_price_history(
            "NVDA", "2026-10-20",
            {"open": 215.98, "high": 218.46, "low": 212.77,
             "close": 216.47, "volume": 79609080}, source="nasdaq")
        await database.upsert_stock_price_history(
            "NVDA", "2026-10-19", {"close": 217.09}, source="nasdaq")
        bars = await database.get_stock_price_history("NVDA", 90)
        assert [b["trade_date"] for b in bars] == ["2026-10-19", "2026-10-20"]
        today = bars[1]
        assert today["close"] == 216.47 and today["last_price"] == 215.0
    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Cycle + scheduler
# ---------------------------------------------------------------------------

def test_refresh_and_store_writes_prices_and_history(stock_db, fake_feed):
    async def scenario():
        await database.add_manual_stock({"symbol": "NVDA", "quantity": 2},
                                        USER_ID)
        await database.add_manual_stock({"symbol": "GBTC", "quantity": 5,
                                         "asset_class": "etf"}, USER_ID)
        svc = StockDataService()
        stats = await svc.refresh_and_store(
            [{"symbol": "NVDA", "asset_class": "stock"},
             {"symbol": "GBTC", "asset_class": "etf"}])
        assert stats["attempted"] == 2 and stats["priced"] == 2
        assert stats["sources"] == {"NVDA": "finnhub-byok", "GBTC": "twelvedata-byok"}
        nvda = await database.get_manual_stock_by_symbol("NVDA", USER_ID)
        assert nvda["price_usd"] == 216.47
        assert nvda["price_source"] == "finnhub-byok"
        gbtc = await database.get_manual_stock_by_symbol("GBTC", USER_ID)
        assert gbtc["price_usd"] == 63.70
        hist = await database.get_stock_price_history("NVDA", 5)
        assert hist and hist[-1]["last_price"] == 216.47
    asyncio.run(scenario())


def test_parse_refresh_times_validation():
    assert parse_refresh_times("09:35,12:00,16:05") == [
        {"hour": 9, "minute": 35}, {"hour": 12, "minute": 0},
        {"hour": 16, "minute": 5}]
    assert parse_refresh_times("09:35,bogus,25:00,16:05") == [
        {"hour": 9, "minute": 35}, {"hour": 16, "minute": 5}]
    # total garbage falls back to the user's 3-slot spec, not zero slots
    assert len(parse_refresh_times("nonsense")) == 3


def test_scheduler_cron_three_weekday_runs_et(stock_db, monkeypatch):
    """The 3 slots fire at the right ET wall-clock times, weekdays only.
    The trigger carries the market timezone itself (recomputed per fire),
    which is what keeps the slots correct across DST transitions."""
    from services.stock_scheduler import StockSchedulerService
    svc = StockSchedulerService()
    svc.enabled = True

    async def scenario():
        await svc.start()
        jobs = svc.scheduler.get_jobs()
        assert len(jobs) == 3
        runs = sorted(j.next_run_time for j in jobs)
        assert all(str(r.tzinfo) == "America/New_York" for r in runs)
        wall = sorted((r.hour, r.minute) for r in runs)
        assert wall == [(9, 35), (12, 0), (16, 5)]
        assert all(r.weekday() < 5 for r in runs)
        await svc.stop()
    asyncio.run(scenario())


def test_scheduler_run_cycle_lock_and_stats(stock_db, monkeypatch):
    """run_cycle takes the advisory lock, calls the feed once, writes stats,
    and a second holder is skipped."""
    from services.stock_scheduler import StockSchedulerService
    svc = StockSchedulerService()

    calls = []

    async def fake_refresh(tracked):
        calls.append(tracked)
        return {"attempted": 1, "priced": 1, "history": 1,
                "sources": {"NVDA": "cnbc"}, "disagreements": []}

    monkeypatch.setattr("services.stock_scheduler.stock_data_service."
                        "refresh_and_store", fake_refresh)
    asyncio.run(database.add_manual_stock({"symbol": "NVDA", "quantity": 1},
                                          USER_ID))
    stats = asyncio.run(svc.run_cycle(reason="test"))
    assert stats["priced"] == 1 and calls[0][0]["symbol"] == "NVDA"
    assert svc.stats["last_attempted"] == 1 and svc.stats["last_priced"] == 1

    # lock held elsewhere -> skip, no feed call
    other = StockSchedulerService()
    import database as db
    assert asyncio.run(db.try_acquire_scheduler_lock(
        "stock_price_refresh", "thief", ttl_seconds=600))
    before = len(calls)
    out = asyncio.run(other.run_cycle())
    assert out == {"skipped": "lock"} and len(calls) == before


# ---------------------------------------------------------------------------
# Router helpers
# ---------------------------------------------------------------------------

def test_enrich_value_and_pnl_math():
    row = {"id": 1, "symbol": "NVDA", "name": "NVIDIA Corporation",
           "quantity": 10, "cost_basis": 150.0, "asset_class": "stock",
           "price_usd": 200.0, "prev_close_usd": 199.0, "change_pct": 0.5,
           "price_source": "cnbc", "last_price_update":
               datetime(2026, 10, 20, 21, 5), "include_in_total": 1}
    out = stocks_router._enrich(row, {})
    assert out["value_usd"] == 2000.0
    assert out["cost_value_usd"] == 1500.0
    assert out["unrealized_pnl_usd"] == 500.0
    assert out["unrealized_pnl_pct"] == 33.33
    assert out["last_price_update"] == "2026-10-20T21:05:00"  # naive UTC

    # live quote overrides the stored row
    out2 = stocks_router._enrich(row, {"NVDA": {"price_usd": 216.47,
                                                "change_pct": -0.29,
                                                "market_status": "POST_MKT",
                                                "source": "cnbc",
                                                "name": None}})
    assert out2["price_usd"] == 216.47 and out2["change_pct"] == -0.29
    assert out2["value_usd"] == 2164.7


def test_add_request_validators():
    from pydantic import ValidationError
    req = stocks_router.StockAddRequest(symbol=" nvda ", quantity=3)
    assert req.symbol == "NVDA"
    with pytest.raises(ValidationError):
        stocks_router.StockAddRequest(symbol="NVDA", quantity=0)
    with pytest.raises(ValidationError):
        stocks_router.StockAddRequest(symbol="BAD SYMBOL", quantity=1)
    with pytest.raises(ValidationError):
        stocks_router.StockAddRequest(symbol="NVDA", quantity=1,
                                      asset_class="crypto")
