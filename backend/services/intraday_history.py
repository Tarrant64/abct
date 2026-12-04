"""
Intraday portfolio valuation series -- ToS-Compliant (CoinGecko + Personal BYOK).

Licensing & ToS Posture:
  - Crypto / tracked tokens: CoinGecko /coins/{id}/market_chart.
  - Manual stocks/ETFs: Strictly opt-in via the self-hosted operator's personal
    BYOK API key (Twelve Data or Tiingo). Zero scraped Yahoo or Nasdaq endpoints.
  - Symbols with no intraday source are reported in `excluded_symbols`.
"""

import asyncio
import logging
import os
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional, Tuple

from services.api_key_manager import get_api_key

logger = logging.getLogger(__name__)

INTRADAY_RANGES = {
    "24h": (1, 300),
    "1w": (7, 3600),
}

_PRICE_CACHE: Dict[str, Tuple[float, List[Tuple[int, float]]]] = {}
_PRICE_TTL_S = 600
_STALE_GUARD_S = 3 * 3600


async def _http_json(url: str, params: Optional[dict] = None,
                     headers: Optional[dict] = None,
                     timeout: float = 15.0):
    from services.http_client import get_client
    client = get_client("intraday_history", timeout=timeout)
    resp = await client.get(url, params=params, headers=headers)
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code} for {url}")
    return resp.json()


async def _coingecko_intraday(cg_id: str, days: int,
                              symbol: str = "") -> List[Tuple[int, float]]:
    key = f"cg:{cg_id}:{days}"
    now = datetime.now(timezone.utc).timestamp()
    hit = _PRICE_CACHE.get(key)
    if hit and now - hit[0] < _PRICE_TTL_S:
        return hit[1]
    try:
        data = await _http_json(
            f"https://api.coingecko.com/api/v3/coins/{cg_id}/market_chart",
            params={"vs_currency": "usd", "days": days},
        )
        pts = [(int(ts / 1000), float(p))
               for ts, p in data.get("prices", []) if p and p > 0]
        if pts:
            _PRICE_CACHE[key] = (now, pts)
        return pts
    except Exception as e:
        if hit and now - hit[0] < _STALE_GUARD_S:
            return hit[1]
        logger.warning("intraday: coingecko %s failed: %s", cg_id, e)
        return []


async def _byok_stock_intraday(symbol: str, days: int) -> List[Tuple[int, float]]:
    """Intraday stock/ETF series via personal BYOK key (Twelve Data / Tiingo)."""
    key = f"stock_byok:{symbol}:{days}"
    now = datetime.now(timezone.utc).timestamp()
    hit = _PRICE_CACHE.get(key)
    if hit and now - hit[0] < _PRICE_TTL_S:
        return hit[1]

    td_key = (await get_api_key("twelvedata")) or os.getenv("TWELVEDATA_API_KEY", "")
    if td_key and td_key.strip():
        try:
            interval = "15min" if days <= 1 else "1h"
            outputsize = "96" if days <= 1 else "168"
            data = await _http_json(
                "https://api.twelvedata.com/time_series",
                params={
                    "symbol": symbol,
                    "interval": interval,
                    "outputsize": outputsize,
                    "apikey": td_key.strip(),
                },
            )
            pts: List[Tuple[int, float]] = []
            from zoneinfo import ZoneInfo
            ny = ZoneInfo("America/New_York")
            for row in (data or {}).get("values") or []:
                dt_str = str(row.get("datetime") or "")
                close = float(row.get("close") or 0)
                if close <= 0 or not dt_str:
                    continue
                fmt = "%Y-%m-%d %H:%M:%S" if len(dt_str) > 10 else "%Y-%m-%d"
                dt = datetime.strptime(dt_str, fmt).replace(tzinfo=ny)
                pts.append((int(dt.timestamp()), close))
            pts.sort(key=lambda x: x[0])
            if pts:
                _PRICE_CACHE[key] = (now, pts)
                return pts
        except Exception as e:
            logger.debug("intraday: twelvedata %s failed: %s", symbol, e)

    tiingo_key = (await get_api_key("tiingo")) or os.getenv("TIINGO_API_KEY", "")
    if tiingo_key and tiingo_key.strip():
        try:
            start_d = (datetime.now(timezone.utc) - timedelta(days=max(days, 3))).strftime("%Y-%m-%d")
            freq = "15min" if days <= 1 else "1hour"
            h_sym = symbol.replace(".", "-")
            rows = await _http_json(
                f"https://api.tiingo.com/iex/{h_sym}/prices",
                params={"startDate": start_d, "resampleFreq": freq, "token": tiingo_key.strip()},
            )
            pts = []
            if isinstance(rows, list):
                for row in rows:
                    iso = str(row.get("date") or "").replace("Z", "+00:00")
                    close = float(row.get("close") or 0)
                    if close > 0 and iso:
                        dt = datetime.fromisoformat(iso)
                        pts.append((int(dt.timestamp()), close))
            pts.sort(key=lambda x: x[0])
            if pts:
                _PRICE_CACHE[key] = (now, pts)
                return pts
        except Exception as e:
            logger.debug("intraday: tiingo %s failed: %s", symbol, e)

    if hit and now - hit[0] < _STALE_GUARD_S:
        return hit[1]
    return []


def _bucketize(series: List[Tuple[int, float]], bucket_s: int) -> Dict[int, float]:
    out: Dict[int, float] = {}
    for ts, price in sorted(series):
        out[ts - (ts % bucket_s)] = price
    return out


def _forward_fill(buckets: Dict[int, float], grid: List[int]) -> List[Optional[float]]:
    aligned: List[Optional[float]] = []
    last: Optional[float] = None
    b = 0
    keys = sorted(buckets)
    for ts in grid:
        while b < len(keys) and keys[b] <= ts:
            last = buckets[keys[b]]
            b += 1
        aligned.append(last)
    return aligned


async def build_intraday_series(user_id: int, rng: str,
                                include_symbols: List[Tuple[str, str, float]],
                                ) -> dict:
    days, bucket_s = INTRADAY_RANGES[rng]
    sem = asyncio.Semaphore(4)

    async def fetch(symbol: str, kind: str):
        async with sem:
            if kind == "stock":
                return symbol, await _byok_stock_intraday(symbol, days)
            return symbol, await _coingecko_intraday(kind, days, symbol=symbol)

    results = await asyncio.gather(*(fetch(s, k) for s, k, _ in include_symbols))
    series_by_symbol = dict(results)

    now_b = int(datetime.now(timezone.utc).timestamp())
    grid = list(range(now_b - days * 86400 - now_b % bucket_s,
                      now_b + bucket_s, bucket_s))

    values = [0.0] * len(grid)
    covered = [False] * len(grid)
    excluded: List[str] = []
    for symbol, _kind, qty in include_symbols:
        pts = series_by_symbol.get(symbol) or []
        if not pts:
            excluded.append(symbol)
            continue
        aligned = _forward_fill(_bucketize(pts, bucket_s), grid)
        for i, p in enumerate(aligned):
            if p is not None:
                values[i] += qty * p
                covered[i] = True

    data = [{"timestamp": ts,
             "value": round(values[i], 2)}
            for i, ts in enumerate(grid) if covered[i]]

    granularity = "5-minute" if bucket_s == 300 else "hourly"
    return {
        "mode": "intraday",
        "granularity": granularity,
        "range": rng,
        "data": data,
        "excluded_symbols": sorted(set(excluded)),
        "as_of": datetime.now(timezone.utc).isoformat(),
        "note": ("Intraday estimate: current position quantities priced "
                 "across the window; stock positions use your optional personal "
                 "BYOK API key when configured."),
    }
