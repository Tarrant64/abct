"""
DexScreener pricing for Cardano native tokens (WQ-0397).

Why: the cardano pricing route was Charli3 -> DefiLlama. Charli3 needs an
API key that this install does not have (is_configured False since the
encryption keychain issue; TapTools, the old change source, is dead), and
DefiLlama's current-price endpoint is price_only -- it never carries a 24h
change. Result: STRIKE/INDY/LQ/IAG/MIN... showed $0.00 24h change on the
dashboard and mobile while their click-through charts (a different,
historical endpoint) showed real movement like STRIKE -5%.

DexScreener is free, keyless, and returns price + 24h change + liquidity
per DEX pair. One batch call (latest/dex/tokens/<comma-list>) covers every
token in CARDANO_TOKEN_POLICIES at once; we pick the deepest-liquidity
pair whose base token matches, which is what the price should be read from.

Known limit observed live (2026-10-24): LQ has no listed pair -> stays
change-0 via the DefiLlama price it already has; a token with no pool is
not silently given someone else's change.
"""

import logging
import time
from datetime import datetime
from typing import Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

DEXSCREENER_TOKENS_URL = "https://api.dexscreener.com/latest/dex/tokens"
_CARDANO_CHAIN = "cardano"
_UNIT_PRICE_CACHE: Dict[str, Tuple[float, float]] = {}  # unit_lower -> (price_usd, ts)
_UNIT_CACHE_TTL_SEC = 300.0


def dexscreener_units(policies: Dict[str, Tuple[str, str]]) -> Dict[str, str]:
    """symbol -> concatenated policy_id + hex_name address that DexScreener
    indexes Cardano tokens under (same units Charli3's map uses)."""
    return {sym: f"{policy}{hexname}"
            for sym, (policy, hexname) in policies.items()}


def _pair_usd_liquidity(pair: dict) -> float:
    try:
        return float((pair.get("liquidity") or {}).get("usd") or 0)
    except (TypeError, ValueError):
        return 0.0


def parse_pairs(
    payload,
    wanted_symbols: List[str],
    unit_to_symbols: Optional[Dict[str, List[str]]] = None,
) -> Dict[str, dict]:
    """Pure: DexScreener /latest/dex/tokens payload ->
    {symbol: {price, change_24h, volume_24h, source_pair}} keeping, per
    requested symbol, the deepest-liquidity pair that actually prices it
    (on Cardano). Matches by exact policy+hex `baseToken.address` first so
    rebranded tickers (e.g. FLOW -> SURF) resolve cleanly."""
    pairs = payload.get("pairs") if isinstance(payload, dict) else payload
    if not pairs:
        return {}
    wanted = {s.upper() for s in wanted_symbols}
    best: Dict[str, dict] = {}
    for p in pairs:
        if (p.get("chainId") or "").lower() != _CARDANO_CHAIN:
            continue
        base = p.get("baseToken") or {}
        base_addr = (base.get("address") or "").lower()
        matched_syms: Set[str] = set()
        if base_addr and unit_to_symbols and base_addr in unit_to_symbols:
            for msym in unit_to_symbols[base_addr]:
                if msym.upper() in wanted:
                    matched_syms.add(msym.upper())
        raw_sym = (base.get("symbol") or "").upper()
        if not matched_syms and raw_sym in wanted:
            matched_syms.add(raw_sym)
        if not matched_syms:
            continue
        try:
            price = float(p.get("priceUsd") or 0)
        except (TypeError, ValueError):
            price = 0.0
        if price <= 0:
            continue
        change = (p.get("priceChange") or {}).get("h24")
        try:
            change = float(change) if change is not None else None
        except (TypeError, ValueError):
            change = None
        cand = {
            "price": price,
            "change_24h": change,
            "volume_24h": (p.get("volume") or {}).get("h24") or 0,
            "liquidity_usd": _pair_usd_liquidity(p),
            "dex": p.get("dexId") or "",
        }
        for sym in matched_syms:
            prev = best.get(sym)
            if prev is None or cand["liquidity_usd"] > prev["liquidity_usd"]:
                best[sym] = cand
    return best


async def get_cardano_token_data(symbols: List[str]) -> Dict[str, dict]:
    """Batched DexScreener lookup (chunked <=28 units/request) for Cardano tokens."""
    from services.pricing import CARDANO_TOKEN_POLICIES
    from services.http_client import get_client

    units = dexscreener_units(CARDANO_TOKEN_POLICIES)
    wanted_upper = [s.upper() for s in symbols]
    unit_to_symbols: Dict[str, List[str]] = {}
    addrs_ordered: List[str] = []
    for sym in wanted_upper:
        u = units.get(sym)
        if not u:
            continue
        ul = u.lower()
        if ul not in unit_to_symbols:
            unit_to_symbols[ul] = []
            addrs_ordered.append(u)
        if sym not in unit_to_symbols[ul]:
            unit_to_symbols[ul].append(sym)

    if not addrs_ordered:
        return {}

    merged: Dict[str, dict] = {}
    try:
        client = get_client("dexscreener", timeout=20.0)
        for i in range(0, len(addrs_ordered), 28):
            chunk = addrs_ordered[i:i + 28]
            resp = await client.get(f"{DEXSCREENER_TOKENS_URL}/{','.join(chunk)}")
            if resp.status_code == 429:
                logger.debug("dexscreener rate limited")
                break
            if resp.status_code != 200:
                logger.debug("dexscreener HTTP %s", resp.status_code)
                continue
            part = parse_pairs(resp.json(), wanted_upper, unit_to_symbols=unit_to_symbols)
            for k, v in part.items():
                prev = merged.get(k)
                if prev is None or v["liquidity_usd"] > prev["liquidity_usd"]:
                    merged[k] = v
        return merged
    except Exception as e:
        logger.warning("dexscreener fetch failed: %s", e)
        return merged


async def get_cardano_unit_prices(units: List[str]) -> Dict[str, float]:
    """Batch-prices arbitrary Cardano native asset units (`policy_id + hex_name`) via DexScreener
    so CNTs not hardcoded in CARDANO_TOKEN_POLICIES (or missing registry tickers) still value accurately."""
    from services.http_client import get_client

    clean_units = list(dict.fromkeys(
        u.strip().lower() for u in units if u and len(u.strip()) >= 56
    ))
    if not clean_units:
        return {}

    now = time.monotonic()
    out: Dict[str, float] = {}
    misses: List[str] = []
    for u in clean_units:
        hit = _UNIT_PRICE_CACHE.get(u)
        if hit and (now - hit[1]) < _UNIT_CACHE_TTL_SEC:
            if hit[0] > 0:
                out[u] = hit[0]
        else:
            misses.append(u)

    if not misses:
        return out

    try:
        client = get_client("dexscreener", timeout=15.0)
        for i in range(0, len(misses), 28):
            chunk = misses[i:i + 28]
            resp = await client.get(f"{DEXSCREENER_TOKENS_URL}/{','.join(chunk)}")
            if resp.status_code != 200:
                continue
            pairs = (resp.json() or {}).get("pairs") or []
            best_liq: Dict[str, Tuple[float, float]] = {}
            for p in pairs:
                if (p.get("chainId") or "").lower() != _CARDANO_CHAIN:
                    continue
                baddr = ((p.get("baseToken") or {}).get("address") or "").lower()
                if not baddr:
                    continue
                try:
                    pusd = float(p.get("priceUsd") or 0)
                except (TypeError, ValueError):
                    pusd = 0.0
                liq = _pair_usd_liquidity(p)
                if pusd <= 0 or liq < 100:
                    continue
                prev = best_liq.get(baddr)
                if prev is None or liq > prev[1]:
                    best_liq[baddr] = (pusd, liq)
            for u in chunk:
                found = best_liq.get(u)
                price_val = found[0] if found else 0.0
                _UNIT_PRICE_CACHE[u] = (price_val, now)
                if price_val > 0:
                    out[u] = price_val
    except Exception as e:
        logger.debug("dexscreener unit batch lookup failed: %s", e)

    return out


def to_price_cache_entry(data: dict) -> dict:
    """Shape a parse_pairs() entry like the pricing service cache rows."""
    return {
        "usd": data["price"],
        "usd_1h_change": 0,
        "usd_24h_change": data.get("change_24h") or 0,
        "market_cap": 0,
        "volume_24h": data.get("volume_24h", 0),
        "source": f"DexScreener:{data.get('dex', '')}".rstrip(":"),
        "data_completeness": "full" if data.get("change_24h") is not None
                             else "price_only",
        "updated_at": datetime.now().isoformat(),
    }
