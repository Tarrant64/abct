"""
Balance History Router — V2 Engine API

Endpoints for collecting, querying, and managing on-chain balance history.
Uses the V2 engine pipeline (expand -> index -> hydrate -> normalize -> enrich)
exclusively. Data is read from wallet_daily_balances.
"""

import logging
import sys
import os
from typing import List

from fastapi import APIRouter, Query, Depends
from pydantic import BaseModel

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from auth_utils import verify_session
from database import (
    get_balance_history_coverage,
    get_user_setting,
    set_user_setting,
    get_username_by_user_id,
)
from middleware.demo_mode import is_demo_user
from services.demo_data_generator import generate_portfolio_history
from services.logging_service import get_logging_service

router = APIRouter(prefix="/balance-history", tags=["balance-history"])
logger = logging.getLogger(__name__)
log_service = get_logging_service()


def _compute_coverage(data: list) -> dict:
    """Compute coverage stats from a list of {date, value, chains} points."""
    if not data:
        return {'oldest_date': None, 'newest_date': None, 'total_days': 0}
    dates = [p['date'] for p in data]
    return {'oldest_date': min(dates), 'newest_date': max(dates), 'total_days': len(dates)}


@router.post("/collect")
async def start_collection(
    user_id: int = Depends(verify_session),
    blockchain: str = Query(None, description="Optional chain filter"),
    max_days: int = Query(3650, description="Max days back to collect (default ~10 years = all history)"),
    force: bool = Query(False, description="Force full re-collection, ignoring existing data"),
):
    """Start background balance history collection via the V2 engine pipeline.

    Triggers a full engine backfill: expand -> index -> hydrate -> normalize -> enrich.
    Falls back to V1 collection if the engine fails to start.
    """
    username = await get_username_by_user_id(user_id)
    if username and await is_demo_user(username):
        return {"status": "completed", "job_id": -1}

    logger.info(f"Balance history collect requested: user={user_id}, chain={blockchain}, max_days={max_days}, force={force}")
    await log_service.info("balance_history", f"Collection requested via engine: user={user_id}, chain={blockchain or 'all'}, max_days={max_days}")

    from engine.orchestrator import backfill_orchestrator
    from engine.models import BackfillRequest, ChainId, WorkDomain
    from engine import db as engine_db

    if blockchain:
        chains = [ChainId(blockchain)]
    else:
        chains = list(ChainId)

    request = BackfillRequest(
        chains=chains,
        domains=[WorkDomain.INDEX, WorkDomain.HYDRATE, WorkDomain.NORMALIZE, WorkDomain.ENRICH_PRICE],
    )

    backfill_id = await backfill_orchestrator.plan_backfill(user_id, request)

    # Create scheduler run record for manual trigger
    run_id = await engine_db.create_scheduler_run(user_id, backfill_id, 'manual')
    backfill_orchestrator.set_run_id(backfill_id, run_id)

    await backfill_orchestrator.run_backfill(backfill_id)

    await log_service.info("balance_history", f"Engine backfill started: id={backfill_id}, run={run_id}")
    return {"status": "started", "job_id": backfill_id}


@router.post("/collect/wallets")
async def start_wallet_collection(
    user_id: int = Depends(verify_session),
    wallet_ids: List[int] = Query(..., description="Wallet IDs to collect"),
    max_days: int = Query(3650),
    force: bool = Query(False),
):
    """Start balance history collection for specific wallets via V2 engine pipeline.

    Routes through the V2 engine (expand -> index -> hydrate -> normalize -> enrich)
    with V1 fallback if the engine fails.
    """
    username = await get_username_by_user_id(user_id)
    if username and await is_demo_user(username):
        return {"status": "completed", "job_id": -1}

    logger.info(f"Balance history collect for wallets requested: user={user_id}, wallets={wallet_ids}")
    await log_service.info("balance_history", f"Wallet-specific collection requested: user={user_id}, wallets={wallet_ids}")

    from engine.orchestrator import backfill_orchestrator
    from engine.models import BackfillRequest, ChainId, WorkDomain
    from engine import db as engine_db

    # Determine chains from the selected wallets
    from database import get_all_wallets
    all_wallets = await get_all_wallets(user_id=user_id)
    selected_chains = set()
    for w in all_wallets:
        if w.get('id') in wallet_ids:
            chain = w.get('blockchain', '').lower()
            if chain:
                selected_chains.add(chain)

    chains = []
    for c in selected_chains:
        try:
            chains.append(ChainId(c))
        except ValueError:
            pass

    if not chains:
        chains = list(ChainId)

    request = BackfillRequest(
        chains=chains,
        wallet_ids=wallet_ids,
        domains=[WorkDomain.INDEX, WorkDomain.HYDRATE, WorkDomain.NORMALIZE, WorkDomain.ENRICH_PRICE],
    )

    backfill_id = await backfill_orchestrator.plan_backfill(user_id, request)

    run_id = await engine_db.create_scheduler_run(user_id, backfill_id, 'manual')
    backfill_orchestrator.set_run_id(backfill_id, run_id)

    await backfill_orchestrator.run_backfill(backfill_id)

    await log_service.info("balance_history", f"Engine wallet backfill started: id={backfill_id}, wallets={wallet_ids}")
    return {"status": "started", "job_id": backfill_id}


@router.get("/collect/status")
async def collection_status(user_id: int = Depends(verify_session)):
    """Poll the current balance history collection job status.

    Checks both V2 engine backfills and V1 jobs, returns whichever is
    more recent. This ensures Data Collectors tab (V1) status is visible
    even when old V2 engine backfill records exist.
    """
    username = await get_username_by_user_id(user_id)
    if username and await is_demo_user(username):
        return {"status": "completed", "progress": 100, "step": "Demo data loaded"}

    # V2 engine status only
    try:
        from engine import db as engine_db
        backfills = await engine_db.get_user_backfills(user_id)
        if backfills:
            latest = backfills[0]  # Sorted by created_at DESC
            status = latest['status']

            step_map = {
                'planning': 'Planning backfill...',
                'running': 'Processing transactions...',
                'completed': 'Collection complete',
                'failed': 'Collection failed',
                'cancelled': 'Cancelled',
            }

            return {
                "job_id": latest['id'],
                "status": status,
                "progress": latest.get('progress_pct', 0),
                "step": step_map.get(status, status),
                "total_items": latest.get('total_work_units', 0),
                "processed_items": latest.get('completed_work_units', 0),
                "error_message": latest.get('error_message'),
            }
    except Exception as e:
        logger.debug(f"Engine status check failed: {e}")

    return {"status": "idle", "progress": 0, "step": "No collection started"}


@router.post("/collect/cancel")
async def cancel_collection(user_id: int = Depends(verify_session)):
    """Cancel a running balance history collection."""
    logger.info(f"Balance history collection cancel requested: user={user_id}")
    await log_service.info("balance_history", f"Collection cancel requested: user={user_id}")

    # Cancel engine backfill
    from engine import db as engine_db
    from engine.orchestrator import backfill_orchestrator
    backfills = await engine_db.get_user_backfills(user_id)
    for bf in backfills:
        if bf['status'] in ('planning', 'running'):
            await backfill_orchestrator.cancel_backfill(bf['id'])
            return {"status": "cancelled"}

    return {"status": "cancelled"}


async def _get_granular_history(user_id: int, rng: str) -> dict:
    """WQ-0385 intraday mode for /balance-history/data (24h/1w).

    Prices CURRENT positions across the intraday window (an estimate -- see
    services/intraday_history). On any failure it degrades to the daily
    series (mode 'daily', granular_available False) instead of erroring.
    """
    from database import get_all_portfolio_positions, get_cache, set_cache
    from services.intraday_history import INTRADAY_RANGES, build_intraday_series

    cache_key = f"bh_granular_{rng}_{user_id}"
    cached = await get_cache(cache_key, user_id=user_id)
    if cached:
        return cached

    try:
        from services.pricing import ASSET_TO_COINGECKO
        positions = await get_all_portfolio_positions(user_id)
        symbols: dict = {}  # symbol -> [kind, total_qty]
        excluded: set = set()
        for p in positions:
            src = (p.get("source_type") or "").lower()
            if src == "nft":
                continue  # NFT floors have no intraday source; excluded
            sym = (p.get("symbol") or "").upper()
            qty = float(p.get("quantity") or 0)
            price = float(p.get("last_price_usd") or 0)
            if not sym or qty <= 0 or price <= 0:
                continue
            if src == "manual_stock":
                kind = "stock"
            else:
                kind = ASSET_TO_COINGECKO.get(sym)
                if not kind:
                    excluded.add(sym)
                    continue
            entry = symbols.setdefault(sym, [kind, 0.0])
            entry[1] += qty

        include = [(s, k, q) for s, (k, q) in symbols.items()]
        result = await build_intraday_series(user_id, rng, include)
        result["excluded_symbols"] = sorted(set(result["excluded_symbols"]) | excluded)
        if len(result["data"]) < 3:
            raise RuntimeError(f"only {len(result['data'])} intraday points")
        await set_cache(cache_key, result, ttl_seconds=120, user_id=user_id)
        return result
    except Exception as e:
        logger.warning("granular history failed (range=%s): %s -- daily fallback", rng, e)
        resp = await get_history_data(user_id=user_id, range=rng,
                                      start_date=None, end_date=None,
                                      granular=False)
        resp["mode"] = "daily"
        resp["granular_unavailable"] = True
        return resp


@router.get("/data")
async def get_history_data(
    user_id: int = Depends(verify_session),
    range: str = Query("1y", description="Time range: 24h, 1w, 1m, 3m, 6m, 1y, 2y, all"),
    start_date: str = Query(None, description="Start date for custom range (YYYY-MM-DD)"),
    end_date: str = Query(None, description="End date for custom range (YYYY-MM-DD)"),
    granular: bool = Query(False, description="Intraday series (5-min 24h, hourly 1w) from live feeds instead of daily totals"),
):
    """Get aggregated balance history data for chart rendering.

    Uses the V2 engine (canonical events + price history) as primary source.
    Falls back to V1 balance_history table if engine has no data.

    granular=true (WQ-0385) switches 24h/1w to services/intraday_history:
    current positions priced against keyless intraday feeds (CoinGecko
    5-min/hourly, personal BYOK history for manual stocks) -- spiky detail the
    daily totals cannot show. Other ranges ignore the flag (no free source
    has finer than daily beyond ~a week) and return the daily series with
    mode 'daily'.
    """
    # granular must be a real bool: direct (non-FastAPI) callers get the
    # Query() marker object, which is truthy -- tests/unit/test_nft_toggle.py
    # calls this function directly and must keep hitting the daily path.
    if granular is True and range in ("24h", "1w"):
        return await _get_granular_history(user_id, range)
    # Demo users get pre-generated fake history
    username = await get_username_by_user_id(user_id)
    if username and await is_demo_user(username):
        range_to_days_demo = {
            '24h': 1, '1w': 7, '1m': 30, '3m': 90,
            '6m': 180, '1y': 365, '2y': 730,
        }
        days_back = range_to_days_demo.get(range, 90)
        history = generate_portfolio_history(days=days_back)
        data = []
        for snap in history:
            data.append({
                'date': snap['snapshot_date'],
                'value': snap['total_value_usd'],
                'chains': snap.get('blockchain_breakdown', {}),
            })
        oldest = data[0]['date'] if data else None
        newest = data[-1]['date'] if data else None
        return {
            'data': data,
            'coverage': {
                'oldest_date': oldest,
                'newest_date': newest,
                'total_days': len(data),
            },
        }

    logger.info(f"Balance history data requested: user={user_id}, range={range}")

    from datetime import datetime, timedelta
    from database import get_unified_daily_totals

    range_to_days = {
        '24h': 1, '1w': 7, '1m': 30, '3m': 90,
        '6m': 180, '1y': 365, '2y': 730,
    }
    days = range_to_days.get(range)  # None for 'all' and 'custom'

    # Determine start_date for the query
    if range == 'custom' and start_date:
        query_start = start_date
    elif days:
        query_start = (datetime.utcnow() - timedelta(days=days)).strftime('%Y-%m-%d')
    else:
        query_start = None  # 'all' — no start filter

    rows = await get_unified_daily_totals(user_id, start_date=query_start)

    # get_unified_daily_totals() sums ALL source types (incl. NFTs) into
    # total_value. This chart feeds the V2 dashboard, whose headline total
    # (/portfolio/instant, /portfolio/all-holdings) excludes NFT value unless
    # the user's include_nfts_in_total preference is on — subtract the NFT
    # component here too so the two agree under both settings
    # (ABCT-NFT-TOGGLE-20260919).
    from routers.portfolio import get_nft_inclusion_preference
    include_nfts = await get_nft_inclusion_preference(user_id)

    data = []
    for row in rows:
        total = row.get('total_value', 0) or 0
        if not include_nfts:
            total = total - (row.get('nft_value', 0) or 0)
        data.append({
            'date': row['date'],
            'value': round(total, 2),
            'total_value': round(total, 2),
            'chains': {},  # Per-chain breakdown not available from unified totals
        })

    # WQ-0386: manual stocks are not in wallet_daily_balances -- overlay the
    # reconstructed daily stock component (services/stock_history) so the
    # chart line agrees with the headline total, which already counts stocks.
    try:
        from services.stock_history import stock_daily_values
        stocks_map = await stock_daily_values(user_id, start_date=query_start)
    except Exception as e:
        logger.debug(f"stock overlay skipped: {e}")
        stocks_map = {}
    if stocks_map:
        for point in data:
            sv = stocks_map.get(point['date'])
            if sv:
                point['value'] = round(point['value'] + sv, 2)
                point['total_value'] = point['value']

    logger.info(f"Balance history: {len(data)} data points from wallet_daily_balances")
    return {'data': data, 'coverage': _compute_coverage(data)}


@router.post("/backfill-prices")
async def backfill_prices(user_id: int = Depends(verify_session)):
    """Re-fetch prices for records missing price data.

    Uses DefiLlama (free) -> CoinGecko fallback via the engine's price enricher.
    Also backfills prices in V1 balance_history table.
    """
    username = await get_username_by_user_id(user_id)
    if username and await is_demo_user(username):
        return {"status": "completed", "updated": 0}

    logger.info(f"Price backfill requested: user={user_id}")
    await log_service.info("balance_history", f"Price backfill requested: user={user_id}")

    # Engine price enrichment for engine_events
    engine_enriched = 0
    try:
        from engine import db as engine_db
        from engine.enrichment.price_enricher import price_enricher

        event_count = await engine_db.get_event_count(user_id)
        if event_count > 0:
            # Find dates with events but no prices
            events = await engine_db.get_events(user_id, limit=500000)
            dates_by_chain = {}
            for evt in events:
                if evt.get('block_time') and evt.get('asset_id') == 'native':
                    from datetime import datetime
                    dt = datetime.utcfromtimestamp(evt['block_time'])
                    date_str = dt.strftime('%Y-%m-%d')
                    chain = evt['chain']
                    if chain not in dates_by_chain:
                        dates_by_chain[chain] = set()
                    dates_by_chain[chain].add(date_str)

            chain_to_symbol = {
                'cardano': 'ADA', 'bitcoin': 'BTC', 'ethereum': 'ETH',
                'solana': 'SOL', 'polygon': 'MATIC', 'base': 'ETH',
            }
            for chain, dates in dates_by_chain.items():
                symbol = chain_to_symbol.get(chain)
                if symbol:
                    prices = await price_enricher.fetch_historical_prices_batch(symbol, sorted(dates))
                    engine_enriched += len(prices)
                    logger.info(f"Engine: enriched {len(prices)} {symbol} prices")
    except Exception as e:
        logger.warning(f"Engine price enrichment failed: {e}")

    return {"status": "completed", "engine_enriched": engine_enriched}


@router.get("/coverage")
async def get_coverage(user_id: int = Depends(verify_session)):
    """Get per-wallet collection coverage info."""
    logger.info(f"Balance history coverage requested: user={user_id}")

    # Include engine coverage info
    engine_info = {}
    try:
        from engine import db as engine_db
        event_count = await engine_db.get_event_count(user_id)
        engine_info['engine_events'] = event_count
        subjects = await engine_db.get_account_subjects(user_id)
        engine_info['engine_accounts'] = len(subjects)
    except Exception:
        pass

    wallets = await get_balance_history_coverage(user_id)
    return {"wallets": wallets, "engine": engine_info}


# ------------------------------------------------------------------
# Schedule endpoints
# ------------------------------------------------------------------

class ScheduleRequest(BaseModel):
    enabled: bool
    interval_hours: int = 24


@router.get("/schedule")
async def get_schedule(user_id: int = Depends(verify_session)):
    """Get the current balance history auto-collection schedule."""
    enabled = await get_user_setting(user_id, 'balance_history_schedule_enabled', '0')
    interval_hours = await get_user_setting(user_id, 'balance_history_schedule_hours', '0')
    return {
        "enabled": enabled == '1',
        "interval_hours": int(interval_hours),
    }


@router.post("/schedule")
async def set_schedule(
    body: ScheduleRequest,
    user_id: int = Depends(verify_session),
):
    """Set the balance history auto-collection schedule."""
    await set_user_setting(user_id, 'balance_history_schedule_enabled', '1' if body.enabled else '0')
    await set_user_setting(user_id, 'balance_history_schedule_hours', str(body.interval_hours))

    # V2 engine scheduler only
    from engine.orchestrator import backfill_orchestrator
    if body.enabled and body.interval_hours > 0:
        await backfill_orchestrator.start_auto_collect(user_id, body.interval_hours)
        await log_service.info("balance_history", f"V2 scheduler started: user={user_id}, interval={body.interval_hours}h")
        logger.info(f"V2 engine scheduler started: user={user_id}, interval={body.interval_hours}h")
    else:
        await backfill_orchestrator.stop_auto_collect(user_id)
        await log_service.info("balance_history", f"V2 scheduler stopped: user={user_id}")
        logger.info(f"V2 engine scheduler stopped: user={user_id}")

    return {
        "status": "ok",
        "enabled": body.enabled,
        "interval_hours": body.interval_hours,
    }


@router.get("/last-run")
async def get_last_run(user_id: int = Depends(verify_session)):
    """Get the most recent collection run info and next scheduled run time."""
    from datetime import datetime, timedelta

    run = None

    # V2 engine scheduler runs only
    try:
        from engine import db as engine_db
        run = await engine_db.get_latest_scheduler_run(user_id)
    except Exception as e:
        logger.debug(f"Failed to get engine last run: {e}")

    # Calculate next run from schedule settings + last run time
    next_run = None
    try:
        enabled = await get_user_setting(user_id, 'balance_history_schedule_enabled', '0')
        interval_hours = int(await get_user_setting(user_id, 'balance_history_schedule_hours', '0'))
        if enabled == '1' and interval_hours > 0 and run and run.get('started_at'):
            started = datetime.fromisoformat(run['started_at'])
            next_dt = started + timedelta(hours=interval_hours)
            next_run = next_dt.isoformat()
    except Exception:
        pass

    return {"run": run, "next_run": next_run}
