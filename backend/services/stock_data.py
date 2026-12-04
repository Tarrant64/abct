"""
Stock Data Service -- ToS-Compliant Personal BYOK + SEC EDGAR Public Domain.

Licensing & ToS Posture:
  - Ticker validation & issuer names: U.S. SEC EDGAR Public Domain
    (`https://www.sec.gov/files/company_tickers_exchange.json`, 17 U.S.C. § 105),
    cached 24 hours with a compliant SEC User-Agent header.
  - Live quotes & daily history: Strictly opt-in Bring-Your-Own-Key (BYOK) using
    the self-hosted operator's own personal API key (Finnhub, Twelve Data,
    Tiingo, or Alpha Vantage) for personal, non-commercial portfolio tracking.
  - Zero scraped web endpoints (no CNBC, Yahoo Finance, or Nasdaq web portals).
  - Without a personal API key configured, manual stock holdings still work
    using SEC EDGAR validation and user-supplied `price_usd` / `cost_basis`.
"""

import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from config import (
    STOCK_QUOTE_CACHE_TTL_SECONDS,
    STOCK_HISTORY_CACHE_TTL_SECONDS,
)
from services.api_key_manager import get_api_key
from services.http_client import get_client

logger = logging.getLogger(__name__)

SEC_EDGAR_TICKERS_URL = "https://www.sec.gov/files/company_tickers_exchange.json"
SEC_EDGAR_HEADERS = {
    "User-Agent": os.getenv("SEC_EDGAR_USER_AGENT", "ABCT self-hosted@abettercryptotracker.com"),
    "Accept": "application/json",
}

CURATED_ETFS: Dict[str, dict] = {
    "IBIT": {"name": "iShares Bitcoin Trust ETF", "asset_class": "etf", "exchange": "NASDAQ"},
    "FBTC": {"name": "Fidelity Wise Origin Bitcoin Fund", "asset_class": "etf", "exchange": "CBOE"},
    "BITB": {"name": "Bitwise Bitcoin ETF", "asset_class": "etf", "exchange": "NYSE Arca"},
    "ARKB": {"name": "ARK 21Shares Bitcoin ETF", "asset_class": "etf", "exchange": "CBOE"},
    "BITW": {"name": "Bitwise 10 Crypto Index Fund", "asset_class": "etf", "exchange": "OTCQX"},
    "GBTC": {"name": "Grayscale Bitcoin Trust ETF", "asset_class": "etf", "exchange": "NYSE Arca"},
    "ETHA": {"name": "iShares Ethereum Trust ETF", "asset_class": "etf", "exchange": "NASDAQ"},
    "ETHE": {"name": "Grayscale Ethereum Trust ETF", "asset_class": "etf", "exchange": "NYSE Arca"},
    "VOO": {"name": "Vanguard S&P 500 ETF", "asset_class": "etf", "exchange": "NYSE Arca"},
    "SPY": {"name": "SPDR S&P 500 ETF Trust", "asset_class": "etf", "exchange": "NYSE Arca"},
    "QQQ": {"name": "Invesco QQQ Trust", "asset_class": "etf", "exchange": "NASDAQ"},
    "VTI": {"name": "Vanguard Total Stock Market ETF", "asset_class": "etf", "exchange": "NYSE Arca"},
    "SCHD": {"name": "Schwab U.S. Dividend Equity ETF", "asset_class": "etf", "exchange": "NYSE Arca"},
    "IWM": {"name": "iShares Russell 2000 ETF", "asset_class": "etf", "exchange": "NYSE Arca"},
    "DIA": {"name": "SPDR Dow Jones Industrial Average ETF", "asset_class": "etf", "exchange": "NYSE Arca"},
    "TLT": {"name": "iShares 20+ Year Treasury Bond ETF", "asset_class": "etf", "exchange": "NASDAQ"},
    "GLD": {"name": "SPDR Gold Shares", "asset_class": "etf", "exchange": "NYSE Arca"},
}

_SYMBOL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9.\-]{0,9}$")
_CLASS_HYPHEN_RE = re.compile(r"^([A-Z]{1,5})-([A-Z])$")
_CLASS_DOT_RE = re.compile(r"^([A-Z]{1,5})\.([A-Z])$")


def normalize_symbol(symbol: str) -> Optional[str]:
    """Uppercase and normalize a ticker (e.g. 'brk-b' -> 'BRK.B'); None if invalid."""
    if not symbol:
        return None
    s = symbol.strip().lstrip("$").upper()
    if not _SYMBOL_RE.match(s):
        return None
    m = _CLASS_HYPHEN_RE.match(s)
    return f"{m.group(1)}.{m.group(2)}" if m else s


def _hyphen_symbol(sym: str) -> str:
    m = _CLASS_DOT_RE.match(sym)
    return f"{m.group(1)}-{m.group(2)}" if m else sym


def _to_float(value) -> Optional[float]:
    if value is None:
        return None
    try:
        if isinstance(value, str):
            value = value.replace("$", "").replace(",", "").replace("%", "").strip()
            if not value or value.upper() in ("N/A", "NONE", "-"):
                return None
        f = float(value)
        return f if f == f else None
    except (TypeError, ValueError):
        return None


def _infer_asset_class(sym: str, name: str = "") -> str:
    if sym in CURATED_ETFS:
        return "etf"
    upper = (name or "").upper()
    for kw in ("ETF", "ETN", "SPDR", "VANGUARD", "ISHARES", "INVESCO", "PROSHARES", "SCHWAB", "GRAYSCALE", "BITWISE", "TRUST"):
        if kw in upper:
            return "etf"
    return "stock"


class StockDataService:
    """Personal BYOK quotes/history + U.S. SEC EDGAR Public Domain ticker directory."""

    def __init__(self):
        self.stats = {
            "byok_calls": 0,
            "byok_failures": 0,
            "sec_edgar_loads": 0,
            "last_quote_run": None,
            "last_error": None,
        }

    @property
    def _client(self):
        return get_client("stock_byok", timeout=15.0, headers={"Accept": "application/json"})

    async def _resolve_personal_keys(self) -> Dict[str, str]:
        keys: Dict[str, str] = {}
        for provider, env_name in (
            ("finnhub", "FINNHUB_API_KEY"),
            ("twelvedata", "TWELVEDATA_API_KEY"),
            ("tiingo", "TIINGO_API_KEY"),
            ("alphavantage", "ALPHAVANTAGE_API_KEY"),
        ):
            try:
                db_val = await get_api_key(provider)
            except Exception:
                db_val = None
            val = db_val or os.getenv(env_name, "")
            if val and val.strip():
                keys[provider] = val.strip()
        return keys

    async def has_quote_key(self) -> bool:
        return bool(await self._resolve_personal_keys())

    async def load_sec_directory(self) -> Dict[str, dict]:
        cache_key = "stock:sec_edgar_directory:v1"
        from database import get_cache, set_cache
        cached = await get_cache(cache_key)
        if isinstance(cached, dict) and cached:
            return cached

        directory: Dict[str, dict] = dict(CURATED_ETFS)
        try:
            sec_client = get_client("sec_edgar", timeout=15.0, headers=SEC_EDGAR_HEADERS)
            resp = await sec_client.get(SEC_EDGAR_TICKERS_URL)
            self.stats["sec_edgar_loads"] += 1
            if resp.status_code == 200:
                payload = resp.json() or {}
                fields = payload.get("fields") or ["cik", "name", "ticker", "exchange"]
                name_idx = fields.index("name") if "name" in fields else 1
                ticker_idx = fields.index("ticker") if "ticker" in fields else 2
                exch_idx = fields.index("exchange") if "exchange" in fields else 3
                for row in payload.get("data") or []:
                    if not isinstance(row, list) or len(row) <= max(name_idx, ticker_idx):
                        continue
                    sym = normalize_symbol(str(row[ticker_idx] or ""))
                    if not sym or sym in directory:
                        continue
                    raw_name = str(row[name_idx] or sym).strip()
                    exch = str(row[exch_idx]).strip() if len(row) > exch_idx and row[exch_idx] else None
                    directory[sym] = {
                        "name": raw_name,
                        "asset_class": _infer_asset_class(sym, raw_name),
                        "exchange": exch,
                    }
                await set_cache(cache_key, directory, ttl_seconds=86400)
        except Exception as e:
            logger.warning("stock_data: SEC EDGAR directory fetch failed: %s", e)
        return directory

    async def lookup_public_ticker(self, symbol: str) -> Optional[dict]:
        sym = normalize_symbol(symbol)
        if not sym:
            return None
        directory = await self.load_sec_directory()
        meta = directory.get(sym)
        if not meta:
            return None
        return {
            "symbol": sym,
            "name": meta.get("name") or sym,
            "asset_class": meta.get("asset_class") or "stock",
            "exchange": meta.get("exchange"),
            "source": "sec-edgar",
        }

    async def get_quotes(self, symbols: List[str], use_cache: bool = True) -> Dict[str, dict]:
        """Quotes for symbols via the operator's personal BYOK key (returns {} if unconfigured)."""
        clean: List[str] = []
        for s in symbols or []:
            n = normalize_symbol(s)
            if n and n not in clean:
                clean.append(n)
        if not clean:
            return {}

        keys = await self._resolve_personal_keys()
        if not keys:
            return {}

        cache_key = "stock:quotes:byok:" + ",".join(sorted(clean))
        if use_cache:
            from database import get_cache
            cached = await get_cache(cache_key)
            if cached:
                return cached

        directory = await self.load_sec_directory()
        result: Dict[str, dict] = {}
        for sym in clean:
            q = await self._quote_single_byok(sym, keys, directory.get(sym) or {})
            if q:
                result[sym] = q

        if result and use_cache:
            from database import set_cache
            await set_cache(cache_key, result, ttl_seconds=STOCK_QUOTE_CACHE_TTL_SECONDS)
        if result:
            self.stats["last_quote_run"] = datetime.now(timezone.utc).isoformat()
        return result

    async def _quote_single_byok(self, sym: str, keys: Dict[str, str], meta: dict) -> Optional[dict]:
        default_name = meta.get("name") or sym
        default_class = meta.get("asset_class") or _infer_asset_class(sym, default_name)
        default_exch = meta.get("exchange")

        if "finnhub" in keys:
            try:
                resp = await self._client.get(
                    "https://finnhub.io/api/v1/quote",
                    params={"symbol": sym, "token": keys["finnhub"]},
                )
                self.stats["byok_calls"] += 1
                if resp.status_code == 200:
                    j = resp.json() or {}
                    price = _to_float(j.get("c"))
                    if price and price > 0:
                        prev = _to_float(j.get("pc"))
                        chg = _to_float(j.get("d"))
                        pct = _to_float(j.get("dp"))
                        return {
                            "price_usd": price,
                            "prev_close_usd": prev,
                            "change": chg,
                            "change_pct": pct,
                            "name": default_name,
                            "market_status": None,
                            "exchange": default_exch,
                            "asset_class": default_class,
                            "quote_time": datetime.now(timezone.utc).isoformat(),
                            "source": "finnhub-byok",
                        }
            except Exception as e:
                self.stats["byok_failures"] += 1
                self.stats["last_error"] = f"finnhub: {e}"

        if "twelvedata" in keys:
            try:
                resp = await self._client.get(
                    "https://api.twelvedata.com/quote",
                    params={"symbol": sym, "apikey": keys["twelvedata"]},
                )
                self.stats["byok_calls"] += 1
                if resp.status_code == 200:
                    j = resp.json() or {}
                    price = _to_float(j.get("close"))
                    if price and price > 0:
                        prev = _to_float(j.get("previous_close"))
                        chg = _to_float(j.get("change"))
                        pct = _to_float(j.get("percent_change"))
                        name = j.get("name") or default_name
                        return {
                            "price_usd": price,
                            "prev_close_usd": prev,
                            "change": chg,
                            "change_pct": pct,
                            "name": name,
                            "market_status": "OPEN" if j.get("is_market_open") else "CLOSED",
                            "exchange": j.get("exchange") or default_exch,
                            "asset_class": _infer_asset_class(sym, name),
                            "quote_time": j.get("datetime"),
                            "source": "twelvedata-byok",
                        }
            except Exception as e:
                self.stats["byok_failures"] += 1
                self.stats["last_error"] = f"twelvedata: {e}"

        if "tiingo" in keys:
            try:
                h_sym = _hyphen_symbol(sym)
                resp = await self._client.get(
                    f"https://api.tiingo.com/iex/{h_sym}",
                    params={"token": keys["tiingo"]},
                )
                self.stats["byok_calls"] += 1
                if resp.status_code == 200:
                    data = resp.json()
                    row = data[0] if isinstance(data, list) and data else (data if isinstance(data, dict) else {})
                    price = _to_float(row.get("tngoLast") or row.get("last") or row.get("close"))
                    if price and price > 0:
                        prev = _to_float(row.get("prevClose"))
                        chg = round(price - prev, 4) if prev else None
                        pct = round((price - prev) / prev * 100, 4) if prev and prev > 0 else None
                        return {
                            "price_usd": price,
                            "prev_close_usd": prev,
                            "change": chg,
                            "change_pct": pct,
                            "name": default_name,
                            "market_status": None,
                            "exchange": default_exch,
                            "asset_class": default_class,
                            "quote_time": row.get("timestamp"),
                            "source": "tiingo-byok",
                        }
            except Exception as e:
                self.stats["byok_failures"] += 1
                self.stats["last_error"] = f"tiingo: {e}"

        if "alphavantage" in keys:
            try:
                h_sym = _hyphen_symbol(sym)
                resp = await self._client.get(
                    "https://www.alphavantage.co/query",
                    params={"function": "GLOBAL_QUOTE", "symbol": h_sym, "apikey": keys["alphavantage"]},
                )
                self.stats["byok_calls"] += 1
                if resp.status_code == 200:
                    gq = (resp.json() or {}).get("Global Quote") or {}
                    price = _to_float(gq.get("05. price"))
                    if price and price > 0:
                        prev = _to_float(gq.get("08. previous close"))
                        chg = _to_float(gq.get("09. change"))
                        pct = _to_float(gq.get("10. change percent"))
                        return {
                            "price_usd": price,
                            "prev_close_usd": prev,
                            "change": chg,
                            "change_pct": pct,
                            "name": default_name,
                            "market_status": None,
                            "exchange": default_exch,
                            "asset_class": default_class,
                            "quote_time": gq.get("07. latest trading day"),
                            "source": "alphavantage-byok",
                        }
            except Exception as e:
                self.stats["byok_failures"] += 1
                self.stats["last_error"] = f"alphavantage: {e}"

        return None

    async def get_history(self, symbol: str, from_date: str, to_date: str,
                          asset_class: str = "stock",
                          use_cache: bool = True) -> List[dict]:
        """Daily bars via personal BYOK key (Twelve Data / Tiingo / Alpha Vantage)."""
        sym = normalize_symbol(symbol)
        if not sym:
            return []
        keys = await self._resolve_personal_keys()
        if not keys:
            return []

        cache_key = f"stock:hist:byok:{sym}:{from_date}:{to_date}"
        if use_cache:
            from database import get_cache
            cached = await get_cache(cache_key)
            if cached:
                return cached

        bars: List[dict] = []
        if "twelvedata" in keys and not bars:
            try:
                resp = await self._client.get(
                    "https://api.twelvedata.com/time_series",
                    params={
                        "symbol": sym,
                        "interval": "1day",
                        "start_date": from_date,
                        "end_date": to_date,
                        "outputsize": "365",
                        "apikey": keys["twelvedata"],
                    },
                )
                if resp.status_code == 200:
                    for row in (resp.json() or {}).get("values") or []:
                        c = _to_float(row.get("close"))
                        d = str(row.get("datetime") or "")[:10]
                        if c and len(d) == 10:
                            bars.append({
                                "date": d,
                                "open": _to_float(row.get("open")),
                                "high": _to_float(row.get("high")),
                                "low": _to_float(row.get("low")),
                                "close": c,
                                "volume": _to_float(row.get("volume")),
                            })
            except Exception as e:
                logger.debug("stock_data: twelvedata history %s failed: %s", sym, e)

        if "tiingo" in keys and not bars:
            try:
                h_sym = _hyphen_symbol(sym)
                resp = await self._client.get(
                    f"https://api.tiingo.com/tiingo/daily/{h_sym}/prices",
                    params={"startDate": from_date, "endDate": to_date, "token": keys["tiingo"]},
                )
                if resp.status_code == 200 and isinstance(resp.json(), list):
                    for row in resp.json():
                        c = _to_float(row.get("close"))
                        d = str(row.get("date") or "")[:10]
                        if c and len(d) == 10:
                            bars.append({
                                "date": d,
                                "open": _to_float(row.get("open")),
                                "high": _to_float(row.get("high")),
                                "low": _to_float(row.get("low")),
                                "close": c,
                                "volume": _to_float(row.get("volume")),
                            })
            except Exception as e:
                logger.debug("stock_data: tiingo history %s failed: %s", sym, e)

        bars.sort(key=lambda b: b["date"])
        if bars and use_cache:
            from database import set_cache
            await set_cache(cache_key, bars, ttl_seconds=STOCK_HISTORY_CACHE_TTL_SECONDS)
        return bars

    async def refresh_and_store(self, tracked: List[dict]) -> dict:
        from database import apply_stock_prices, upsert_stock_price_history

        symbols = [s for s in (normalize_symbol(t.get("symbol")) for t in tracked or []) if s]
        symbols = list(dict.fromkeys(symbols))
        result = {"attempted": len(symbols), "priced": 0, "history": 0, "sources": {}, "disagreements": []}
        if not symbols or not await self.has_quote_key():
            return result

        quotes = await self.get_quotes(symbols)
        result["priced"] = len(quotes)
        for sym, q in quotes.items():
            result["sources"][sym] = q.get("source")

        if quotes:
            await apply_stock_prices({
                sym: {
                    "price_usd": q["price_usd"],
                    "prev_close_usd": q.get("prev_close_usd"),
                    "change_pct": q.get("change_pct"),
                    "source": q.get("source"),
                }
                for sym, q in quotes.items()
            })

        trade_date = self.market_date()
        for sym, q in quotes.items():
            try:
                await upsert_stock_price_history(
                    sym, trade_date, {"last_price": q["price_usd"]}, source=q.get("source")
                )
                result["history"] += 1
            except Exception as e:
                logger.warning("stock_data: history upsert %s: %s", sym, e)
        return result

    @staticmethod
    def market_date() -> str:
        try:
            from zoneinfo import ZoneInfo
            from config import STOCK_MARKET_TZ
            return datetime.now(ZoneInfo(STOCK_MARKET_TZ)).date().isoformat()
        except Exception:
            return datetime.now(timezone.utc).date().isoformat()

    async def backfill_history(self, symbol: str, asset_class: str, days: int = 90) -> int:
        if not await self.has_quote_key():
            return 0
        from database import upsert_stock_price_history
        to_d = datetime.now(timezone.utc).date()
        from_d = to_d - timedelta(days=days)
        bars = await self.get_history(symbol, from_d.isoformat(), to_d.isoformat(), asset_class)
        n = 0
        for bar in bars:
            if not bar.get("date"):
                continue
            await upsert_stock_price_history(symbol, bar["date"], {
                "open": bar.get("open"),
                "high": bar.get("high"),
                "low": bar.get("low"),
                "close": bar.get("close"),
                "volume": bar.get("volume"),
                "last_price": bar.get("close"),
            }, source="byok")
            n += 1
        return n


stock_data_service = StockDataService()
