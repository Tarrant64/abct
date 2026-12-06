"""
Pricing Service - Smart chain-aware routing with fallback sources.

Routing strategy:
- Cardano tokens: Charli3 -> DefiLlama
- Major coins (BTC, ETH, ADA, SOL, etc.): CoinGecko -> CMC -> Coinbase -> CoinPaprika -> DefiLlama
- Other tokens (DeFi mapped in CoinGecko): CoinGecko -> CoinPaprika -> DefiLlama

Historical prices:
- Cardano tokens: Charli3 OHLCV -> DefiLlama chart -> CoinGecko
- Other tokens: Engine cache -> DefiLlama chart -> CoinGecko

All three routing groups run in parallel via asyncio.gather().
"""

import asyncio
import httpx
import logging
import random
import time
from typing import Dict, Optional, List
from datetime import datetime, timedelta, timezone
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import CEXPLORER_API_KEY, CEXPLORER_BASE_URL, CMC_API_KEY, CMC_BASE_URL
from services.http_client import get_client, fetch_with_retry

logger = logging.getLogger(__name__)

COINGECKO_BASE_URL = "https://api.coingecko.com/api/v3"
# Minimum seconds between CoinGecko spot refreshes of the same symbol.
CG_MIN_REFRESH_S = 90   # (legacy name; the snapshot call is now shared, see _fetch_from_coingecko)


def _env_num(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


# Cadence knobs (docs: dashboard/docs/PRICING_CADENCE.md)
PRICE_ON_DEMAND_MIN_AGE_S = _env_num("PRICE_ON_DEMAND_MIN_AGE", 300)       # seconds
PRICE_ON_DEMAND_MAX_PER_HOUR = int(_env_num("PRICE_ON_DEMAND_MAX_PER_HOUR", 12))
COINBASE_BASE_URL = "https://api.coinbase.com/v2"

# Map our asset names to CoinGecko IDs
ASSET_TO_COINGECKO = {
    'ADA': 'cardano',
    'BTC': 'bitcoin',
    'ETH': 'ethereum',
    'SOL': 'solana',
    'ALGO': 'algorand',
    'MATIC': 'polygon-ecosystem-token',  # POL (ex-MATIC)
    # Stablecoins
    'USDC': 'usd-coin',
    'USDT': 'tether',
    'DAI': 'dai',
    # DeFi tokens
    'INDY': 'indigo-dao-governance-token',
    'LQ': 'liqwid-finance',
    'MIN': 'minswap',
    'SUNDAE': 'sundaeswap',
    'WRT': 'wingriders',
    'DJED': 'djed',
    'SHEN': 'shen',
    'LENFI': 'aada-finance',
    'AGIX': 'singularitynet',
    'SNEK': 'snek',
    'STRIKE': 'strike-2',  # Cardano Strike Finance ('strike-finance' is a dead id)
    'IAG': 'iagon',
    'FLDT': 'fluidtokens',
    'XER': 'xerberus',
    'NIGHT': 'midnight-3',
    'FLOW': 'flow-lending',
    # Chain native tokens
    'XRP': 'ripple',
    'HBAR': 'hedera-hashgraph',
    'EGLD': 'elrond-erd-2',
    'SUI': 'sui',
    'APT': 'aptos',
    'FIL': 'filecoin',
    'BNB': 'binancecoin',
    'AVAX': 'avalanche-2',
    'TRX': 'tron',
    'LINK': 'chainlink',
    'HNT': 'helium',
    'LTC': 'litecoin',
    'DOGE': 'dogecoin',
    'ZEC': 'zcash',
    'XMR': 'monero',
    'SCRT': 'secret',
    'DOT': 'polkadot',
    'KSM': 'kusama',
    'NEAR': 'near',
    'ICP': 'internet-computer',
    'TON': 'the-open-network',
    'XTZ': 'tezos',
    'XLM': 'stellar',
    'VET': 'vechain',
    'VTHO': 'vethor-token',
    'STX': 'blockstack',
    'KAS': 'kaspa',
    'ERG': 'ergo',
    'KLAY': 'klay-token',
    'ARB': 'arbitrum',
    'MINA': 'mina-protocol',
    'ZIL': 'zilliqa',
    'WAVES': 'waves',
    'IOTA': 'iota',
    'MOBILE': 'helium-mobile',
    # Cosmos ecosystem
    'ATOM': 'cosmos',
    'OSMO': 'osmosis',
    'TIA': 'celestia',
    'INJ': 'injective-protocol',
    'SEI': 'sei-network',
    'AKT': 'akash-network',
    'DYDX': 'dydx-chain',
}

# Map our asset names to CoinMarketCap symbols
ASSET_TO_CMC = {
    'ADA': 'ADA',
    'BTC': 'BTC',
    'ETH': 'ETH',
    'SOL': 'SOL',
    'ALGO': 'ALGO',
    'MATIC': 'POL',  # Polygon rebranded to POL
    'USDC': 'USDC',
    'USDT': 'USDT',
    'DAI': 'DAI',
    'INDY': 'INDY',
    'MIN': 'MIN',
    'SNEK': 'SNEK',
    'AGIX': 'AGIX',
    'XRP': 'XRP',
    'HBAR': 'HBAR',
    'EGLD': 'EGLD',
    'SUI': 'SUI',
    'APT': 'APT',
    'FIL': 'FIL',
    'BNB': 'BNB',
    'AVAX': 'AVAX',
    'TRX': 'TRX',
    'LINK': 'LINK',
    'HNT': 'HNT',
    'LTC': 'LTC',
    'DOGE': 'DOGE',
    'ZEC': 'ZEC',
    'XMR': 'XMR',
    'SCRT': 'SCRT',
    'DOT': 'DOT',
    'KSM': 'KSM',
    'NEAR': 'NEAR',
    'ICP': 'ICP',
    'TON': 'TON',
    'XTZ': 'XTZ',
    'XLM': 'XLM',
    'VET': 'VET',
    'VTHO': 'VTHO',
    'STX': 'STX',
    'KAS': 'KAS',
    'ERG': 'ERG',
    'KLAY': 'KLAY',
    'ARB': 'ARB',
    'MINA': 'MINA',
    'ZIL': 'ZIL',
    'WAVES': 'WAVES',
    'IOTA': 'IOTA',
    'MOBILE': 'MOBILE',
    'ATOM': 'ATOM',
    'OSMO': 'OSMO',
    'TIA': 'TIA',
    'INJ': 'INJ',
    'SEI': 'SEI',
    'AKT': 'AKT',
    'DYDX': 'DYDX',
}

# Map token symbols to their policy IDs and asset names for pricing/Charli3
# Format: {symbol: (policy_id, hex_asset_name)}
CARDANO_TOKEN_POLICIES = {
    'INDY': ('533bb94a8850ee3ccbe483106489399112b74c905342cb1792a797a0', '494e4459'),
    'LQ': ('da8c30857834c6ae7203935b89278c532b3995245295456f993e1d24', '4c51'),
    'MIN': ('29d222ce763455e3d7a09a665ce554f00ac89d2e99a1a83d267170c6', '4d494e'),
    'SUNDAE': ('9a9693a9a37912a5097918f97918d15240c92ab729a0b7c4aa144d77', '53554e444145'),
    'DJED': ('8db269c3ec630e06ae29f74bc39edd1f87c819f1056206e879a1cd61', '446a65644d6963726f555344'),
    'SHEN': ('8db269c3ec630e06ae29f74bc39edd1f87c819f1056206e879a1cd61', '5368656e4d6963726f555344'),
    'SNEK': ('279c909f348e533da5808898f87f9a14bb2c3dfbbacccd631d927a3f', '534e454b'),
    'STRIKE': ('f13ac4d66b3ee19a6aa0f2a22298737bd907cc95121662fc971b5275', '535452494b45'),
    'IAG': ('5d16cc1a177b5d9ba9cfa9793b07e60f1fb70fea1f8aef064415d114', '494147'),
    'AGIX': ('f43a62fdc3965df486de8a0d32fe800963589c41b38946602a0dc535', '41474958'),
    'XER': ('6d06570ddd778ec7c0cca09d381eca194e90c8cffa7582879735dbde', '584552'),
    'NIGHT': ('0691b2fecca1ac4f53cb6dfb00b7013e561d1f34403b957cbb5af1fa', '4e49474854'),
    'FLOW': ('2d9db8a89f074aa045eab177f23a3395f62ced8b53499a9e4ad46c80', '464c4f57'),
    'SURF': ('2d9db8a89f074aa045eab177f23a3395f62ced8b53499a9e4ad46c80', '464c4f57'),
    'RSERG': ('04b95368393c821f180deee8229fbd941baaf9bd748ebcdbf7adbb14', '7273455247'),
    'NMKR': ('5dac8536653edc12f6f5e1045d8164b9f59998d3bdc300fc92843489', '4e4d4b52'),
    'DRIP': ('af2e27f580f7f08e93190a81f72462f153026d06450924726645891b', '44524950'),
    'WRT': ('c0ee29a85b13209423b10447d3c2e6a50641a15c57770e27cb9d5073', '57696e67526964657273'),
    'VYFI': ('804f5544c1962a40546827cab750a88404dc7108c0f588b72c2e2c91', '56594649'),
    'COPI': ('b6a7467ea1deb012808ef4e87b5ff371e85f7142d7b356a40d9b42a0', '436f726e75636f70696173205b76696120436861696e506f72742e696f5d'),
    'HOSKY': ('a0028f350aaabe0545fdcb56b039bfb08e4bb4d8c4d7c3c7d481c235', '484f534b59'),
    'WMTX': ('e5a42a1a1d3d1da71b0449663c32798725888d2eb0843c4dabeca05a', '576f726c644d6f62696c65546f6b656e58'),
    'BOOK': ('51a5e236c4de3af2b8020442e2a26f454fda3b04cb621c1294a0ef34', '424f4f4b'),
    'NTX': ('edfd7a1d77bcb8b884c474bdc92a16002d1fb720e454fa6e99344479', '4e5458'),
    'LENFI': ('8fef2d34078659493ce161a6c7fba4b56afefa8535296a5743f69587', '41414441'),
    'USDM': ('c48cbb3d5e57ed56e276bc45f99ab39abe94e6cd7ac39fb402da47ad', '0014df105553444d'),
}

# Major coins that can be priced by multiple sources
MAJOR_SYMBOLS = {
    # Original
    'ADA', 'BTC', 'ETH', 'SOL', 'MATIC', 'ALGO', 'USDC', 'USDT', 'DAI',
    'XRP', 'HBAR', 'EGLD', 'SUI', 'APT', 'FIL', 'BNB', 'AVAX', 'TRX', 'LINK', 'HNT',
    # UTXO chains
    'LTC', 'DOGE', 'ZEC', 'KAS', 'ERG', 'XMR',
    # Privacy chains
    'SCRT',
    # Cosmos ecosystem
    'ATOM', 'OSMO', 'TIA', 'INJ', 'SEI', 'AKT', 'DYDX',
    # Substrate chains
    'DOT', 'KSM',
    # Other L1s
    'NEAR', 'ICP', 'TON', 'XTZ', 'XLM', 'VET', 'VTHO', 'STX',
    'KLAY', 'ARB', 'MINA', 'ZIL', 'WAVES', 'IOTA', 'MOBILE',
}


def _classify_symbol(symbol: str) -> str:
    """Classify a symbol for smart routing."""
    upper = symbol.upper()
    if upper in CARDANO_TOKEN_POLICIES and upper not in MAJOR_SYMBOLS:
        return 'cardano'
    elif upper in MAJOR_SYMBOLS:
        return 'major'
    else:
        return 'other'


class PricingService:
    """Service for fetching and caching cryptocurrency prices with smart chain-aware routing."""

    def __init__(self):
        self.cache: Dict[str, dict] = {}
        self.cache_duration = timedelta(minutes=5)
        self.last_fetch: Optional[datetime] = None
        # CoinGecko cooldown: skip CoinGecko for 60s after a 429
        self._coingecko_cooldown_until: Optional[datetime] = None
        # Stale cache: backup of last known good prices for graceful degradation
        self._stale_cache: Dict[str, dict] = {}
        # CoinGecko API key (loaded from DB on first use)
        self._cg_api_key: Optional[str] = None
        self._cg_key_loaded = False
        self._cg_fetch_lock = asyncio.Lock()
        # --- cadence (PRICING_CADENCE.md) ---
        self._slot_lock = asyncio.Lock()
        self._cg_snapshot_at: Optional[datetime] = None
        self._cg_calls_total = 0
        self.snapshot_at: Optional[datetime] = None      # last refresh that produced valid prices
        self._last_attempt_at: Optional[float] = None    # monotonic, any refresh attempt
        self._ondemand_times: List[float] = []
        self._cadence_stats = {"ondemand_served": 0, "ondemand_declined": 0, "scheduled": 0}

    def _needs_price(self, symbol: str) -> bool:
        """True when `symbol` has no price fresher than cache_duration.

        The fallback fetchers (CMC, Coinbase, CoinPaprika, DefiLlama) only run
        for symbols that still "need" a price. They used to test `usd == 0`,
        but self.cache keeps the last value forever, so once CoinGecko was
        rate limited (429) nothing ever refreshed the price: it froze at the
        last CoinGecko success (ABCT-V2 stale prices, 2026-11-23). A missing
        or unparseable updated_at counts as stale.
        """
        entry = self.cache.get(symbol.upper() if isinstance(symbol, str) else symbol) or self.cache.get(symbol) or {}
        if not entry.get('usd', 0) > 0:
            return True
        try:
            at = datetime.fromisoformat(entry.get('updated_at'))
        except (TypeError, ValueError):
            return True
        return datetime.now() - at >= self.cache_duration

    def _cg_in_cooldown(self) -> bool:
        """CoinGecko backoff: the shared gate's exponential backoff (2->15 min)
        plus any legacy per-service cooldown."""
        from services import coingecko_gate
        if coingecko_gate.in_backoff():
            return True
        return bool(self._coingecko_cooldown_until and datetime.now() < self._coingecko_cooldown_until)

    def _is_cg_pro_key(self, key: str) -> bool:
        """Detect CoinGecko Pro API key (starts with 'CG-' and is 32+ chars)."""
        return key.startswith("CG-") and len(key) >= 32

    def _get_cg_base_url(self) -> str:
        """Return CoinGecko base URL (pro endpoint if a Pro key is configured)."""
        if self._cg_api_key and self._is_cg_pro_key(self._cg_api_key):
            return "https://pro-api.coingecko.com/api/v3"
        return COINGECKO_BASE_URL

    async def _get_cg_headers(self) -> dict:
        """Get CoinGecko request headers with API key if configured.

        Supports both demo keys (x-cg-demo-api-key header) and Pro keys
        (x-cg-pro-api-key header with pro-api.coingecko.com base URL).
        """
        if not self._cg_key_loaded:
            try:
                from database import get_api_key
                self._cg_api_key = await get_api_key("coingecko")
                if self._cg_api_key:
                    if self._is_cg_pro_key(self._cg_api_key):
                        logger.info("CoinGecko Pro API key loaded from database")
                    else:
                        logger.info("CoinGecko demo API key loaded from database")
            except Exception:
                pass
            self._cg_key_loaded = True

        if self._cg_api_key:
            if self._is_cg_pro_key(self._cg_api_key):
                return {"x-cg-pro-api-key": self._cg_api_key}
            return {"x-cg-demo-api-key": self._cg_api_key}
        return {}

    async def get_prices(self, symbols: list = None, force_refresh: bool = False, scheduled: bool = False) -> Dict[str, float]:
        """
        Get current USD prices for specified symbols.

        Smart routing: classifies symbols by chain and routes to best-fit API.
        Cardano tokens -> Charli3, Major coins -> CoinGecko/CMC, Others -> CoinGecko.
        All three groups run in parallel.
        """
        if symbols is None:
            symbols = ['ADA', 'BTC', 'ETH']

        # Cadence gate: CoinGecko and every fallback source run only when a
        # symbol is older than the 5-minute freshness rule AND a refresh slot
        # is available (>= PRICE_ON_DEMAND_MIN_AGE since the last attempt, and
        # under the hourly cap). Concurrent callers coalesce on the slot lock;
        # everyone else is served the cached snapshot. Scheduled refreshes
        # bypass the age/cap but still obey the gate's backoff and budget.
        known = [s for s in symbols
                 if ASSET_TO_COINGECKO.get(s.upper()) or s.upper() in CARDANO_TOKEN_POLICIES]
        fetched = False
        if not scheduled and not any(self._needs_price(s) for s in known):
            pass
        elif not scheduled and not self._slot_available():
            self._cadence_stats["ondemand_declined"] += 1
        else:
            async with self._slot_lock:
                if not scheduled and not any(self._needs_price(s) for s in known):
                    pass    # coalesced: the previous holder refreshed these
                elif not scheduled and not self._slot_available():
                    self._cadence_stats["ondemand_declined"] += 1
                else:
                    self._take_slot(scheduled)
                    fetched = True
                    cardano_syms = [s for s in symbols if _classify_symbol(s) == 'cardano']
                    major_syms = [s for s in symbols if _classify_symbol(s) == 'major']
                    other_syms = [s for s in symbols if _classify_symbol(s) == 'other']
                    await asyncio.gather(
                        self._fetch_cardano_prices(cardano_syms),
                        self._fetch_major_prices(major_syms),
                        self._fetch_other_prices(other_syms),
                        return_exceptions=True
                    )
        if not fetched and known and all(self.cache.get(s.upper(), {}).get('usd', 0) > 0 for s in known):
            return {s: self.cache.get(s.upper(), self.cache.get(s, {})).get('usd', 0) for s in symbols}

        # Only update last_fetch if we got at least some valid prices
        has_valid_prices = any(self.cache.get(s.upper(), {}).get('usd', 0) > 0 for s in symbols)
        if has_valid_prices and fetched:
            self.snapshot_at = datetime.now(timezone.utc)
        if has_valid_prices:
            self.last_fetch = datetime.now()
            for s in symbols:
                price_data = self.cache.get(s.upper())
                if price_data and price_data.get('usd', 0) > 0:
                    self._stale_cache[s.upper()] = price_data.copy()

        # Build result, falling back to stale cache for any symbols still at 0
        result = {}
        for s in symbols:
            price = self.cache.get(s, {}).get('usd', 0)
            if price == 0 and s.upper() in self._stale_cache:
                stale_price = self._stale_cache[s.upper()].get('usd', 0)
                if stale_price > 0:
                    logger.info(f"Using stale cached price for {s}: ${stale_price}")
                    price = stale_price
            result[s] = price

        # Write current prices to engine price cache for today
        if has_valid_prices and fetched:
            try:
                from engine import db as engine_db
                today = datetime.now().strftime('%Y-%m-%d')
                prices_to_cache = []
                for s in symbols:
                    p = result.get(s, 0)
                    cg_id = ASSET_TO_COINGECKO.get(s.upper())
                    if p > 0 and cg_id:
                        prices_to_cache.append({
                            'asset_id': cg_id,
                            'date': today,
                            'price_usd': p,
                            'source': 'pricing_service'
                        })
                if prices_to_cache:
                    await engine_db.upsert_prices_batch(prices_to_cache)
            except Exception:
                pass  # Don't break current pricing if engine cache write fails

        return result

    # ============ Cadence ============

    def _slot_available(self) -> bool:
        now = time.monotonic()
        if self._last_attempt_at is not None and now - self._last_attempt_at < PRICE_ON_DEMAND_MIN_AGE_S:
            return False
        self._ondemand_times = [t for t in self._ondemand_times if now - t < 3600]
        return len(self._ondemand_times) < PRICE_ON_DEMAND_MAX_PER_HOUR

    def _take_slot(self, scheduled: bool) -> None:
        now = time.monotonic()
        self._last_attempt_at = now
        if scheduled:
            self._cadence_stats["scheduled"] += 1
        else:
            self._ondemand_times.append(now)
            self._cadence_stats["ondemand_served"] += 1

    def cadence_stats_and_reset(self) -> dict:
        out = dict(self._cadence_stats)
        for k in self._cadence_stats:
            self._cadence_stats[k] = 0
        return out

    async def refresh_interval_s(self) -> int:
        """PRICE_REFRESH_MINUTES, else 30 min keyless / 10 min with a CoinGecko key."""
        env = os.environ.get("PRICE_REFRESH_MINUTES")
        if env:
            try:
                return max(60, int(float(env) * 60))
            except ValueError:
                pass
        await self._get_cg_headers()
        return 600 if self._cg_api_key else 1800

    def snapshot_info(self) -> dict:
        """Additive payload fields: when prices were last refreshed + backoff state."""
        from services import coingecko_gate
        at = self.snapshot_at
        if at is None:
            ts = [e.get('updated_at') for e in self.cache.values() if isinstance(e, dict) and e.get('updated_at')]
            if ts:
                try:
                    at = datetime.fromisoformat(max(ts)).astimezone(timezone.utc)
                except (TypeError, ValueError):
                    at = None
        return {
            "prices_as_of": at.strftime('%Y-%m-%dT%H:%M:%SZ') if at else None,
            "price_refresh_backing_off": coingecko_gate.in_backoff(),
        }

    async def _record_snapshot(self) -> None:
        """Store one row per symbol per refresh (price_snapshots) so short-range
        charts can be drawn from our own points instead of calling CoinGecko."""
        try:
            import aiosqlite
            from config import DATABASE_PATH
            ts = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            rows = [(ts, sym, float(e['usd'])) for sym, e in self.cache.items()
                    if isinstance(e, dict) and e.get('source') == 'CoinGecko' and e.get('usd', 0) > 0]
            async with aiosqlite.connect(DATABASE_PATH) as db:
                await db.execute("CREATE TABLE IF NOT EXISTS price_snapshots "
                                 "(ts TEXT NOT NULL, symbol TEXT NOT NULL, usd REAL NOT NULL, "
                                 "PRIMARY KEY (ts, symbol))")
                await db.executemany("INSERT OR IGNORE INTO price_snapshots VALUES (?,?,?)", rows)
                await db.execute("DELETE FROM price_snapshots WHERE ts < datetime('now','-35 days')")
                await db.commit()
        except Exception as e:
            logger.debug(f"price snapshot not recorded: {e}")

    async def price_refresh_loop(self) -> None:
        """Background refresh of ALL tracked prices (1 batched CoinGecko call)."""
        await asyncio.sleep(random.uniform(30, 120))     # stagger restarts
        while True:
            try:
                symbols = list(set(ASSET_TO_COINGECKO.keys()) | set(CARDANO_TOKEN_POLICIES.keys()))
                await self.get_prices(symbols, scheduled=True)
            except Exception as e:
                logger.warning(f"scheduled price refresh failed: {e}")
            await asyncio.sleep(await self.refresh_interval_s())

    # ============ Smart Routing Groups ============

    async def _fetch_cardano_prices(self, symbols: List[str]) -> None:
        """Route: Charli3 -> DefiLlama for Cardano tokens."""
        if not symbols:
            return

        # Try Charli3 first
        try:
            from services.charli3 import charli3_service
            charli3_results = await charli3_service.get_token_prices_batch(symbols)
            for sym, data in charli3_results.items():
                if data and data.get('price', 0) > 0:
                    self.cache[sym] = {
                        'usd': data['price'],
                        'usd_1h_change': data.get('change_1h', 0),
                        'usd_24h_change': data.get('change_24h', 0),
                        'market_cap': 0,
                        'volume_24h': data.get('volume_24h', 0),
                        'source': 'Charli3',
                        'data_completeness': 'partial',
                        'updated_at': datetime.now().isoformat()
                    }
        except Exception as e:
            logger.warning(f"Charli3 pricing failed: {e}")

        # DefiLlama final fallback (price only -- its current-price endpoint
        # carries no change field, hence the DexScreener enrichment below).
        missing = [s for s in symbols if self._needs_price(s.upper())]
        if missing:
            await self._fetch_from_defillama(missing)

        # WQ-0397: neither source that survives without an API key here
        # (Charli3 is keyless-dead -> None, DefiLlama is price_only) carries a
        # 24h change, so cardano natives showed a flat 0.00% everywhere while
        # their click-through charts moved. Enrich every cardano symbol we
        # hold a price for with DexScreener's deepest-pool change (it can
        # also refine the price itself to the same pool the change comes
        # from -- one consistent reading per token). Tokens DexScreener
        # doesn't index (e.g. LQ) keep price + 0 rather than borrowed data.
        try:
            from services.dexscreener import (get_cardano_token_data,
                                              to_price_cache_entry)
            # Query DexScreener for ALL requested Cardano tokens (both enriching 24h change on
            # DefiLlama-priced tokens AND pricing CNTs like SURF/rsERG/NMKR that DefiLlama misses).
            ds = await get_cardano_token_data(symbols)
            for sym, data in ds.items():
                entry = to_price_cache_entry(data)
                prev = self.cache.get(sym) or {}
                # never overwrite a good price with a stale/thin pool quote
                if prev.get('usd', 0) > 0 and not data.get('liquidity_usd'):
                    entry['usd'] = prev['usd']
                # keep richer fields already present
                entry.setdefault('market_cap', prev.get('market_cap', 0))
                self.cache[sym] = entry
        except Exception as e:
            logger.debug(f"DexScreener change enrichment failed: {e}")

    async def _fetch_major_prices(self, symbols: List[str]) -> None:
        """Route: CoinGecko -> CMC -> Coinbase -> DefiLlama for major coins."""
        if not symbols:
            return

        # CoinGecko (skip if in cooldown)
        if self._cg_in_cooldown():
            logger.info(f"Skipping CoinGecko (cooldown), going to CMC for majors")
        else:
            await self._fetch_from_coingecko(symbols)

        # CMC fallback
        missing_for_cmc = [s for s in symbols if self._needs_price(s)
                          and s.upper() in ASSET_TO_CMC]
        if missing_for_cmc and CMC_API_KEY:
            await self._fetch_from_cmc(missing_for_cmc)

        # Coinbase fallback
        still_missing = [s for s in symbols if self._needs_price(s)]
        if still_missing:
            await self._fetch_from_coinbase(still_missing)

        # CoinPaprika fallback (free, no key required)
        missing_for_cp = [s for s in symbols if self._needs_price(s)]
        if missing_for_cp:
            await self._fetch_from_coinpaprika(missing_for_cp)

        # DefiLlama final fallback
        still_missing_2 = [s for s in symbols if self._needs_price(s)
                          and s.upper() in ASSET_TO_COINGECKO]
        if still_missing_2:
            await self._fetch_from_defillama(still_missing_2, include_major=True)

    async def _fetch_other_prices(self, symbols: List[str]) -> None:
        """Route: CoinGecko -> CoinPaprika -> DefiLlama for other tokens (DeFi tokens mapped in CoinGecko)."""
        if not symbols:
            return

        # CoinGecko (skip if in cooldown)
        if self._cg_in_cooldown():
            logger.info(f"Skipping CoinGecko (cooldown) for other tokens")
        else:
            await self._fetch_from_coingecko(symbols)

        # CoinPaprika fallback (free, no key required)
        missing_for_cp = [s for s in symbols if self._needs_price(s)]
        if missing_for_cp:
            await self._fetch_from_coinpaprika(missing_for_cp)

        # DefiLlama fallback
        still_missing = [s for s in symbols if self._needs_price(s)
                        and s.upper() in ASSET_TO_COINGECKO]
        if still_missing:
            await self._fetch_from_defillama(still_missing, include_major=True)

    # ============ Individual Source Fetchers ============

    async def _fetch_from_coingecko(self, symbols: List[str]) -> None:
        """Refresh the shared CoinGecko snapshot.

        ONE batched /coins/markets call covers every tracked id (see
        PRICING_CADENCE.md), whatever subset the caller asked for. The major
        and "other" routing groups both land here; the lock + age check make
        them share a single call.
        """
        if not any(ASSET_TO_COINGECKO.get(s.upper()) for s in symbols):
            return
        symbol_map = {cg: sym for sym, cg in ASSET_TO_COINGECKO.items()}
        async with self._cg_fetch_lock:
            at = self._cg_snapshot_at
            if at and (datetime.now() - at).total_seconds() < 30:
                return   # a concurrent group just did it
            if self._cg_in_cooldown():
                return
            await self._fetch_from_coingecko_locked(sorted(symbol_map), symbol_map)

    async def _fetch_from_coingecko_locked(self, all_cg_ids: List[str], symbol_map: Dict[str, str]) -> None:
        try:
            client = get_client("coingecko", timeout=30.0)
            cg_headers = await self._get_cg_headers()
            cg_base = self._get_cg_base_url()
            cg_ids = all_cg_ids
            response = await fetch_with_retry(
                client, "GET",
                f"{cg_base}/coins/markets",
                params={
                    'ids': ','.join(sorted(cg_ids)),
                    'vs_currency': 'usd',
                    'per_page': 250,
                    'price_change_percentage': '1h,24h'
                },
                headers=cg_headers
            )

            if response.status_code == 200:
                data = response.json()
                for coin in data:
                    cg_id = coin.get('id')
                    symbol = symbol_map.get(cg_id)
                    if symbol and coin.get('current_price'):
                        self.cache[symbol] = {
                            'usd': coin.get('current_price', 0),
                            'usd_1h_change': coin.get('price_change_percentage_1h_in_currency', 0) or 0,
                            'usd_24h_change': coin.get('price_change_percentage_24h', 0) or 0,
                            'market_cap': coin.get('market_cap', 0) or 0,
                            'volume_24h': coin.get('total_volume', 0) or 0,
                            'total_supply': coin.get('total_supply'),
                            'circulating_supply': coin.get('circulating_supply'),
                            'max_supply': coin.get('max_supply'),
                            'image': coin.get('image', ''),
                            'source': 'CoinGecko',
                            'data_completeness': 'full',
                            'updated_at': datetime.now().isoformat()
                        }
                self._cg_snapshot_at = datetime.now()
                self._cg_calls_total += 1
                await self._record_snapshot()
                logger.info(f"CoinGecko: fetched prices for {len(data)} tokens")
            elif response.status_code == 429:
                # the shared gate already set the exponential backoff
                logger.warning(f"CoinGecko RATE LIMITED (429) - gate backoff active, attempting fallbacks for {len(cg_ids)} symbols: {list(symbol_map.values())}")
            else:
                logger.warning(f"CoinGecko API error: {response.status_code}")

        except Exception as e:
            logger.error(f"CoinGecko fetch error: {e}")

    async def _fetch_from_cmc(self, symbols: List[str]) -> None:
        """Fetch prices from CoinMarketCap API (requires API key)."""
        from services.coingecko_gate import note_fallback_use; note_fallback_use(len(symbols))
        if not CMC_API_KEY:
            logger.debug("CMC API key not configured, skipping")
            return

        cmc_symbols = []
        symbol_map = {}
        for symbol in symbols:
            if not self._needs_price(symbol.upper()):
                continue
            cmc_symbol = ASSET_TO_CMC.get(symbol.upper())
            if cmc_symbol:
                cmc_symbols.append(cmc_symbol)
                symbol_map[cmc_symbol] = symbol.upper()

        if not cmc_symbols:
            return

        try:
            client = get_client("coinmarketcap", timeout=30.0)
            response = await client.get(
                f"{CMC_BASE_URL}/cryptocurrency/quotes/latest",
                params={'symbol': ','.join(cmc_symbols), 'convert': 'USD'},
                headers={
                    'X-CMC_PRO_API_KEY': CMC_API_KEY,
                    'Accept': 'application/json'
                }
            )

            if response.status_code == 200:
                data = response.json()
                coins = data.get('data', {})
                fetched_count = 0

                for cmc_symbol, coin_data in coins.items():
                    our_symbol = symbol_map.get(cmc_symbol)
                    if not our_symbol:
                        continue

                    quote = coin_data.get('quote', {}).get('USD', {})
                    price = quote.get('price', 0)

                    if price and price > 0:
                        self.cache[our_symbol] = {
                            'usd': price,
                            'usd_1h_change': quote.get('percent_change_1h', 0) or 0,
                            'usd_24h_change': quote.get('percent_change_24h', 0) or 0,
                            'market_cap': quote.get('market_cap', 0) or 0,
                            'volume_24h': quote.get('volume_24h', 0) or 0,
                            'source': 'CoinMarketCap',
                            'data_completeness': 'full',
                            'updated_at': datetime.now().isoformat()
                        }
                        fetched_count += 1

                if fetched_count > 0:
                    logger.info(f"CoinMarketCap: fetched prices for {fetched_count} tokens")
            elif response.status_code == 429:
                logger.warning("CoinMarketCap rate limited")
            else:
                logger.warning(f"CoinMarketCap API error: {response.status_code}")

        except Exception as e:
            logger.error(f"CoinMarketCap fetch error: {e}")

    async def _fetch_from_coinbase(self, symbols: List[str]) -> None:
        """Fetch prices from Coinbase public API (no auth required, fallback source)."""
        from services.coingecko_gate import note_fallback_use; note_fallback_use(len(symbols))
        coinbase_symbols = {'ADA', 'BTC', 'ETH', 'SOL', 'MATIC', 'USDC', 'USDT', 'DAI',
                            'XRP', 'HBAR', 'SUI', 'APT', 'FIL', 'AVAX', 'LINK'}

        try:
            client = get_client("coinbase_public", timeout=30.0)
            for symbol in symbols:
                if symbol.upper() not in coinbase_symbols:
                    continue
                if not self._needs_price(symbol.upper()):
                    continue

                cb_symbol = 'POL' if symbol.upper() == 'MATIC' else symbol.upper()

                response = await client.get(
                    f"{COINBASE_BASE_URL}/prices/{cb_symbol}-USD/spot"
                )

                if response.status_code == 200:
                    data = response.json()
                    price = float(data.get('data', {}).get('amount', 0))
                    if price > 0:
                        self.cache[symbol.upper()] = {
                            'usd': price,
                            'usd_1h_change': 0,
                            'usd_24h_change': 0,
                            'market_cap': 0,
                            'source': 'Coinbase',
                            'data_completeness': 'price_only',
                            'updated_at': datetime.now().isoformat()
                        }
                        logger.info(f"Coinbase: got price for {symbol}: ${price}")
                else:
                    logger.debug(f"Coinbase API error for {symbol}: {response.status_code}")

        except Exception as e:
            logger.error(f"Coinbase fetch error: {e}")

    async def _fetch_from_coinpaprika(self, symbols: List[str]) -> None:
        """Fetch prices from CoinPaprika API (free, no key required)."""
        from services.coingecko_gate import note_fallback_use; note_fallback_use(len(symbols))
        try:
            from services.coinpaprika import coinpaprika_service
            to_fetch = [s for s in symbols if self._needs_price(s.upper())]
            if not to_fetch:
                return

            results = await coinpaprika_service.get_prices_batch(to_fetch)
            fetched_count = 0
            for symbol, price_data in results.items():
                price = price_data.get('usd')
                if price and price > 0:
                    self.cache[symbol] = {
                        'usd': price,
                        'usd_1h_change': price_data.get('usd_1h_change', 0) or 0,
                        'usd_24h_change': price_data.get('usd_24h_change', 0) or 0,
                        'market_cap': price_data.get('market_cap', 0) or 0,
                        'volume_24h': price_data.get('volume_24h', 0) or 0,
                        'source': 'CoinPaprika',
                        'data_completeness': 'full',
                        'updated_at': datetime.now().isoformat()
                    }
                    fetched_count += 1
            if fetched_count > 0:
                logger.info(f"CoinPaprika: fetched prices for {fetched_count} tokens")
        except Exception as e:
            logger.warning(f"CoinPaprika fetch error: {e}")

    async def _fetch_from_defillama(self, symbols: List[str], include_major: bool = False) -> None:
        """Fetch prices from DefiLlama API (free, no key required)."""
        from services.coingecko_gate import note_fallback_use; note_fallback_use(len(symbols))
        try:
            client = get_client("defilama", timeout=30.0)
            units = []
            symbol_to_unit = {}

            for symbol in symbols:
                upper_symbol = symbol.upper()
                if not self._needs_price(upper_symbol):
                    continue

                if include_major and upper_symbol in ASSET_TO_COINGECKO:
                    cg_id = ASSET_TO_COINGECKO[upper_symbol]
                    unit = f"coingecko:{cg_id}"
                    units.append(unit)
                    symbol_to_unit[unit] = upper_symbol
                elif upper_symbol in CARDANO_TOKEN_POLICIES:
                    policy_id, asset_name = CARDANO_TOKEN_POLICIES[upper_symbol]
                    unit = f"cardano:{policy_id}{asset_name}"
                    units.append(unit)
                    symbol_to_unit[unit] = upper_symbol

            if not units:
                return

            response = await client.get(
                f"https://coins.llama.fi/prices/current/{','.join(units)}"
            )

            if response.status_code == 200:
                data = response.json()
                coins = data.get('coins', {})
                fetched_count = 0
                for unit, price_data in coins.items():
                    symbol = symbol_to_unit.get(unit)
                    if symbol and price_data.get('price'):
                        self.cache[symbol] = {
                            'usd': price_data.get('price', 0),
                            'usd_1h_change': 0,
                            'usd_24h_change': 0,
                            'market_cap': 0,
                            'confidence': price_data.get('confidence', 0),
                            'source': 'DefiLlama',
                            'data_completeness': 'price_only',
                            'updated_at': datetime.now().isoformat()
                        }
                        fetched_count += 1
                if fetched_count > 0:
                    logger.info(f"DefiLlama: fetched prices for {fetched_count} tokens")
            else:
                logger.warning(f"DefiLlama API error: {response.status_code}")

        except Exception as e:
            logger.error(f"DefiLlama fetch error: {e}")

    # ============ Historical Prices ============

    async def get_historical_prices(self, symbols: List[str] = None, days: int = 30) -> Dict[str, List[dict]]:
        """
        Get historical prices for specified symbols.

        Routing:
        1. Engine price cache (for days > 90)
        2. Charli3 OHLCV (for Cardano tokens)
        3. DefiLlama chart (for non-Cardano, free unlimited)
        4. CoinGecko market_chart (final fallback)
        """
        if symbols is None:
            symbols = ['ADA', 'BTC', 'ETH', 'SOL', 'MATIC']

        historical_data = {}
        end_date = datetime.now().strftime('%Y-%m-%d')
        start_date = (datetime.now() - timedelta(days=days)).strftime('%Y-%m-%d')

        # Step 1: Check engine price cache (for daily granularity, days > 90)
        if days > 90:
            try:
                from engine import db as engine_db
                for symbol in symbols:
                    cg_id = ASSET_TO_COINGECKO.get(symbol)
                    if not cg_id:
                        continue
                    cached = await engine_db.get_prices(cg_id, start_date, end_date)
                    if cached and len(cached) >= days * 0.8:
                        historical_data[symbol] = [
                            {'date': row['date'], 'price': row['price_usd'], 'time': row['date']}
                            for row in cached if row.get('price_usd', 0) > 0
                        ]
                        logger.info(f"Engine cache hit: {len(historical_data[symbol])} daily prices for {symbol}")
            except Exception as e:
                logger.warning(f"Engine price cache lookup failed: {e}")

        symbols_to_fetch = [s for s in symbols if s not in historical_data]
        if not symbols_to_fetch:
            return historical_data

        # Step 2: Charli3 OHLCV for Cardano tokens
        cardano_to_fetch = [s for s in symbols_to_fetch if s.upper() in CARDANO_TOKEN_POLICIES]
        if cardano_to_fetch:
            await self._fetch_historical_charli3(cardano_to_fetch, days, historical_data)

        # Step 3: DefiLlama chart for remaining symbols
        remaining = [s for s in symbols_to_fetch if s not in historical_data]
        if remaining:
            await self._fetch_historical_defillama(remaining, days, historical_data)

        # Step 4: CoinGecko as final fallback
        still_remaining = [s for s in symbols_to_fetch if s not in historical_data]
        if still_remaining:
            await self._fetch_historical_coingecko(still_remaining, days, historical_data)

        return historical_data

    async def _fetch_historical_charli3(self, symbols: List[str], days: int, historical_data: dict) -> None:
        """Fetch OHLCV history from Charli3 for Cardano tokens."""
        try:
            from services.charli3 import charli3_service
            if not await charli3_service.is_configured():
                return

            now_ts = int(datetime.now().timestamp())
            from_ts = now_ts - (days * 86400)
            resolution = "1d" if days > 7 else "60min"

            for symbol in symbols:
                candles = await charli3_service.get_ohlcv_history(
                    symbol, resolution=resolution, from_ts=from_ts, to_ts=now_ts
                )
                if candles:
                    historical_data[symbol] = []
                    for candle in candles:
                        ts = candle['time']
                        dt = datetime.fromtimestamp(ts)
                        if days <= 90:
                            time_value = ts
                            date_str = dt.strftime('%Y-%m-%d %H:%M')
                        else:
                            time_value = dt.strftime('%Y-%m-%d')
                            date_str = dt.strftime('%Y-%m-%d')

                        historical_data[symbol].append({
                            'date': date_str,
                            'price': candle['close'],
                            'time': time_value,
                            'open': candle.get('open'),
                            'high': candle.get('high'),
                            'low': candle.get('low'),
                            'close': candle.get('close'),
                            'volume': candle.get('volume'),
                        })
                    logger.info(f"Charli3: fetched {len(candles)} OHLCV candles for {symbol}")

        except Exception as e:
            logger.warning(f"Charli3 historical fetch failed: {e}")

    async def _fetch_historical_defillama(self, symbols: List[str], days: int, historical_data: dict) -> None:
        """Fetch historical prices from DefiLlama chart endpoint."""
        sem = asyncio.Semaphore(5)

        async def fetch_one(symbol: str):
            async with sem:
                cg_id = ASSET_TO_COINGECKO.get(symbol.upper())
                if not cg_id:
                    return

                try:
                    client = get_client("defilama", timeout=15.0)
                    # DefiLlama chart endpoint (only use start, not both start+end)
                    now_ts = int(datetime.now().timestamp())
                    from_ts = now_ts - (days * 86400)
                    period = "1d" if days > 7 else "1h"
                    span = days if period == "1d" else days * 24

                    response = await client.get(
                        f"https://coins.llama.fi/chart/coingecko:{cg_id}",
                        params={"start": from_ts, "span": span, "period": period}
                    )

                    if response.status_code == 200:
                        data = response.json()
                        coins = data.get('coins', {})
                        coin_key = f"coingecko:{cg_id}"
                        coin_data = coins.get(coin_key, {})
                        prices = coin_data.get('prices', [])

                        if prices:
                            historical_data[symbol] = []
                            for entry in prices:
                                ts = entry.get('timestamp', 0)
                                price = entry.get('price', 0)
                                dt = datetime.fromtimestamp(ts)

                                if days <= 90:
                                    time_value = ts
                                    date_str = dt.strftime('%Y-%m-%d %H:%M')
                                else:
                                    time_value = dt.strftime('%Y-%m-%d')
                                    date_str = dt.strftime('%Y-%m-%d')

                                historical_data[symbol].append({
                                    'date': date_str,
                                    'price': price,
                                    'time': time_value
                                })
                            logger.info(f"DefiLlama: fetched {len(prices)} historical prices for {symbol}")
                    else:
                        logger.debug(f"DefiLlama chart error for {symbol}: {response.status_code}")

                except Exception as e:
                    logger.warning(f"DefiLlama historical fetch error for {symbol}: {e}")

        await asyncio.gather(*[fetch_one(s) for s in symbols], return_exceptions=True)

    async def _fetch_historical_coingecko(self, symbols: List[str], days: int, historical_data: dict) -> None:
        """Fetch historical prices from CoinGecko (final fallback)."""
        try:
            client = get_client("coingecko_historical", timeout=15.0)
            cg_headers = await self._get_cg_headers()
            cg_base = self._get_cg_base_url()
            for symbol in symbols:
                cg_id = ASSET_TO_COINGECKO.get(symbol)
                if not cg_id:
                    continue

                try:
                    response = await fetch_with_retry(
                        client, "GET",
                        f"{cg_base}/coins/{cg_id}/market_chart",
                        params={'vs_currency': 'usd', 'days': days},
                        headers=cg_headers
                    )
                except Exception as req_err:
                    logger.warning(f"CoinGecko historical request failed for {symbol}: {req_err}")
                    continue

                if response.status_code == 200:
                    data = response.json()
                    prices = data.get('prices', [])

                    historical_data[symbol] = []
                    for timestamp_ms, price in prices:
                        timestamp_sec = int(timestamp_ms / 1000)
                        dt = datetime.fromtimestamp(timestamp_sec)

                        if days <= 90:
                            time_value = timestamp_sec
                            date_str = dt.strftime('%Y-%m-%d %H:%M')
                        else:
                            time_value = dt.strftime('%Y-%m-%d')
                            date_str = dt.strftime('%Y-%m-%d')

                        historical_data[symbol].append({
                            'date': date_str,
                            'price': price,
                            'time': time_value
                        })

                    logger.info(f"CoinGecko: fetched {len(prices)} historical prices for {symbol} (days={days})")

                    # Write daily prices back to engine cache
                    if days > 90:
                        try:
                            from engine import db as engine_db
                            prices_to_cache = [
                                {'asset_id': cg_id, 'date': e['date'][:10], 'price_usd': e['price'], 'source': 'coingecko'}
                                for e in historical_data[symbol]
                                if isinstance(e['time'], str) and e['price'] > 0
                            ]
                            if prices_to_cache:
                                await engine_db.upsert_prices_batch(prices_to_cache)
                                logger.info(f"Cached {len(prices_to_cache)} daily prices for {symbol} in engine")
                        except Exception as cache_err:
                            logger.warning(f"Failed to cache prices for {symbol}: {cache_err}")

                elif response.status_code == 429:
                    logger.warning(f"CoinGecko rate limited for {symbol}, skipping remaining")
                    break
                else:
                    logger.warning(f"CoinGecko historical API error for {symbol}: {response.status_code}")

                await asyncio.sleep(0.5)

        except Exception as e:
            logger.error(f"Error fetching historical prices from CoinGecko: {e}")

    # ============ Utility Methods ============

    async def get_price(self, symbol: str) -> float:
        """Get current USD price for a single symbol."""
        prices = await self.get_prices([symbol])
        return prices.get(symbol.upper(), 0)

    async def get_all_tracked_prices(self) -> Dict[str, dict]:
        """Get prices for all tracked assets with metadata."""
        all_symbols = set(ASSET_TO_COINGECKO.keys()) | set(CARDANO_TOKEN_POLICIES.keys())
        await self.get_prices(list(all_symbols))
        return self.cache.copy()

    async def get_trending_coins(self) -> List[dict]:
        """
        Get trending coins. Tries CoinGecko first, falls back to CoinPaprika.
        """
        # Try CoinGecko trending (always available on free tier)
        try:
            client = get_client("coingecko", timeout=15.0)
            cg_base = self._get_cg_base_url()
            cg_headers = await self._get_cg_headers()
            response = await client.get(
                f"{cg_base}/search/trending",
                headers=cg_headers
            )
            if response.status_code == 200:
                data = response.json()
                trending = []
                for item in data.get('coins', [])[:10]:
                    coin = item.get('item', {})
                    trending.append({
                        'name': coin.get('name'),
                        'symbol': coin.get('symbol', '').upper(),
                        'thumb': coin.get('thumb'),
                        'market_cap_rank': coin.get('market_cap_rank'),
                        'price_btc': coin.get('price_btc', 0),
                        'source': 'CoinGecko'
                    })
                return trending
        except Exception as e:
            logger.warning(f"CoinGecko trending failed: {e}")

        # CoinPaprika fallback for trending
        try:
            from services.coinpaprika import coinpaprika_service
            return await coinpaprika_service.get_trending()
        except Exception as e:
            logger.warning(f"CoinPaprika trending fallback failed: {e}")

        return []

    def _is_cache_valid(self) -> bool:
        """Check if cache is still valid."""
        if not self.last_fetch:
            return False
        return datetime.now() - self.last_fetch < self.cache_duration

    def get_cached_prices(self) -> Dict[str, dict]:
        """Get cached prices without fetching."""
        return self.cache.copy()


async def resolve_coingecko_id(symbol: str, blockchain: Optional[str] = None) -> Optional[str]:
    """Resolve a CoinGecko ID for a given symbol.

    Resolution chain:
    1. ASSET_TO_COINGECKO dict (static mapping)
    2. engine_token_info DB (wallet-discovered tokens)
    3. CoinGecko /search API (persisted for future lookups)
    4. CoinPaprika /search fallback (if CoinGecko search fails)
    """
    upper = symbol.upper()

    # 1. Static mapping
    cg_id = ASSET_TO_COINGECKO.get(upper)
    if cg_id:
        return cg_id

    # 2. Engine token info DB
    try:
        from engine import db as engine_db
        cg_id = await engine_db.get_coingecko_id_by_symbol(upper, chain=blockchain)
        if cg_id:
            return cg_id
    except Exception as e:
        logger.debug(f"Engine DB lookup failed for {upper}: {e}")

    # 3. CoinGecko /search API
    try:
        client = get_client("coingecko", timeout=15.0)
        cg_headers = await pricing_service._get_cg_headers()
        cg_base = pricing_service._get_cg_base_url()
        response = await client.get(
            f"{cg_base}/search",
            params={"query": upper},
            headers=cg_headers
        )
        if response.status_code == 200:
            data = response.json()
            for coin in data.get("coins", []):
                if coin.get("symbol", "").upper() == upper:
                    cg_id = coin["id"]
                    # Persist to engine_token_info for future lookups
                    try:
                        chain_for_db = blockchain or "unknown"
                        from engine import db as engine_db
                        await engine_db.upsert_token_info(
                            chain=chain_for_db,
                            asset_id=f"search:{upper}",
                            symbol=upper,
                            coingecko_id=cg_id
                        )
                        logger.info(f"Resolved and cached CoinGecko ID for {upper}: {cg_id}")
                    except Exception:
                        pass
                    return cg_id
    except Exception as e:
        logger.warning(f"CoinGecko search failed for {upper}: {e}")

    # 4. CoinPaprika fallback — use its search to find the coin, then try to
    #    map back to a CoinGecko-style ID via the coin name.
    try:
        from services.coinpaprika import coinpaprika_service
        results = await coinpaprika_service.search_token(upper)
        for coin in results:
            if coin.get("symbol", "").upper() == upper:
                # CoinPaprika found it; derive a plausible CoinGecko ID from the name
                cp_name = coin.get("name", "").lower().replace(" ", "-")
                if cp_name:
                    logger.info(f"CoinPaprika resolved {upper} -> name '{cp_name}' (rank {coin.get('rank')})")
                    return cp_name
    except Exception as e:
        logger.warning(f"CoinPaprika search fallback failed for {upper}: {e}")

    return None


# Singleton instance
pricing_service = PricingService()
