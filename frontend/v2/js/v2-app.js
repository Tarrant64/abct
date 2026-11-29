/**
 * ABCT V2 Dashboard — Main Application
 * Professional frontend redesign using same backend APIs as V1.
 *
 * API Endpoints Used:
 *   /portfolio/instant     — Quick portfolio totals
 *   /portfolio/summary     — Full portfolio with chain data
 *   /portfolio/all-holdings — All holdings for the assets table
 *   /prices/all            — All cached prices
 *   /balance-history/data  — Chart data
 *   /transactions/stats    — Transaction stats
 *   /exchanges/all         — Exchange balances
 *   /defi/summary          — DeFi positions
 *   /nfts/all/summary      — NFT totals
 *   /search                — Global search
 *   /auth/verify           — Auth verification
 *   /prices/global         — Global market data
 */

// ============================================================================
// AUTH & FETCH
// ============================================================================

const API_BASE = '';

async function v2Fetch(url, options = {}) {
    options.credentials = options.credentials || 'same-origin';
    const token = localStorage.getItem('abct_token');
    if (token) {
        options.headers = {
            ...options.headers,
            'Authorization': `Bearer ${token}`
        };
    }
    return fetch(url, options);
}

// ============================================================================
// STATE
// ============================================================================

let v2State = {
    portfolio: null,
    prices: {},
    holdings: [],
    chartData: null,
    sortCol: 'value',
    sortDir: 'desc',
    showZero: false,
    filterText: '',
    privacyMode: false,
    currentChartRange: '1w',
    sidebarCollapsed: localStorage.getItem('v2_sidebar_collapsed') === 'true',
    chartInstance: null,
    sparklines: {},
    // WQ-0385: 'smooth' = daily totals; 'detail' = intraday feeds (24H/1W only)
    chartDetail: localStorage.getItem('v2_chart_detail') === 'true',
    totalPortfolioValue: 0,
    instantBreakdown: null,  // Cache /portfolio/instant breakdown for reconciliation
};

// Sequence counter — prevents a slow in-flight loadHoldings() from overwriting
// results from a newer (refresh-triggered) call that already completed.
let _holdingsLoadSeq = 0;

// Symbol-to-chain mapping for donut chart (all-holdings lacks blockchain field)
const SYMBOL_TO_CHAIN = {
    'ADA': 'cardano', 'BTC': 'bitcoin', 'ETH': 'ethereum', 'SOL': 'solana',
    'POL': 'polygon', 'MATIC': 'polygon', 'ALGO': 'algorand', 'BNB': 'bsc',
    'AVAX': 'avalanche', 'TRX': 'tron', 'XRP': 'xrp', 'HBAR': 'hedera',
    'EGLD': 'multiversx', 'SUI': 'sui', 'APT': 'aptos', 'FIL': 'filecoin',
    'LTC': 'litecoin', 'DOGE': 'dogecoin', 'ZEC': 'zcash', 'XTZ': 'tezos',
    'STX': 'stacks', 'VET': 'vechain', 'ATOM': 'cosmos', 'NEAR': 'near',
    'ICP': 'icp', 'DOT': 'polkadot', 'XLM': 'stellar', 'FTM': 'fantom',
    'TON': 'ton',
    // Cardano native tokens
    'INDY': 'cardano', 'MIN': 'cardano', 'SNEK': 'cardano', 'SUNDAE': 'cardano',
    'WMT': 'cardano', 'AGIX': 'cardano', 'DJED': 'cardano', 'SHEN': 'cardano',
    'NMKR': 'cardano', 'LQ': 'cardano', 'IAG': 'cardano', 'STRIKE': 'cardano',
    'LENFI': 'cardano', 'OPTIM': 'cardano', 'ENCS': 'cardano', 'BOOK': 'cardano',
    'NEWM': 'cardano', 'COPI': 'cardano', 'GENS': 'cardano', 'HUNT': 'cardano',
    'JPG': 'cardano', 'HOSKY': 'cardano', 'MILK': 'cardano', 'NTX': 'cardano',
    'CLAY': 'cardano', 'FLDT': 'cardano', 'CSWAP': 'cardano', 'GERO': 'cardano',
    'MELD': 'cardano', 'PAVIA': 'cardano', 'CNETA': 'cardano', 'CLAP': 'cardano',
    'VYFI': 'cardano', 'IUSD': 'cardano', 'WINGRIDERS': 'cardano',
};

// Determine blockchain for a holding (frontend inference since all-holdings lacks blockchain)
function inferBlockchain(holding) {
    // If the backend provided a blockchain, use it
    if (holding.blockchain) return holding.blockchain.toLowerCase();
    if (holding.chain) return holding.chain.toLowerCase();
    // Infer from source field — tokens/staking/defi without blockchain are Cardano native
    const symbol = (holding.symbol || '').toUpperCase();
    if (SYMBOL_TO_CHAIN[symbol]) return SYMBOL_TO_CHAIN[symbol];
    // Source-based inference
    const source = (holding.source || '').toLowerCase();
    if (source === 'token' || source === 'staking' || source === 'defi' || source === 'defi_summary') {
        return 'cardano';  // Native tokens in this tracker are Cardano-first
    }
    if (source === 'exchange') return 'exchange';
    return 'other';
}

// ============================================================================
// INITIALIZATION
// ============================================================================

document.addEventListener('DOMContentLoaded', async () => {
    // Apply saved theme
    loadSavedTheme();

    // Apply sidebar state
    if (v2State.sidebarCollapsed) {
        const sidebar = document.getElementById('v2Sidebar');
        const layout = document.getElementById('v2Layout');
        if (sidebar) sidebar.classList.add('collapsed');
        if (layout) layout.classList.add('sidebar-collapsed');
    }

    // Privacy mode
    v2State.privacyMode = localStorage.getItem('v2_privacy') === 'true';
    if (v2State.privacyMode) {
        document.body.classList.add('privacy-mode');
    }

    // Set active nav from current path
    setActiveNav();

    // Only load dashboard data on the main dashboard page (index.html)
    // Sub-pages handle their own data loading via inline scripts + v2-shell.js
    const isDashboard = document.getElementById('heroValue') !== null;
    if (isDashboard) {
        await loadDashboard();
        initCollectHistory();
    }

    // Initialize global search on all pages
    initGlobalSearch();
});

// ============================================================================
// DATA LOADING
// ============================================================================

async function loadDashboard() {
    try {
        // Chain-loading visual for the chart + donut + assets table
        startChainLoader('chartChainLoader', { width: 900, height: 300, absolute: true });
        startChainLoader('assetsTableChainLoader', { width: 900, height: 180 });
        // Use cached fetch if available (v2-cache.js loaded), fall back to raw v2Fetch
        var useCached = typeof v2CachedFetch === 'function';

        // Fire all requests in parallel — with caching for instant page revisits
        var results = await Promise.allSettled([
            useCached ? v2CachedFetch('/prices/all') : v2Fetch('/prices/all').then(function(r) { return r.ok ? r.json().then(function(d) { return { data: d }; }) : { data: null }; }),
            useCached ? v2CachedFetch('/portfolio/instant') : v2Fetch('/portfolio/instant').then(function(r) { return r.ok ? r.json().then(function(d) { return { data: d }; }) : { data: null }; }),
            useCached ? v2CachedFetch('/balance-history/data?range=1w') : v2Fetch('/balance-history/data?range=1w').then(function(r) { return r.ok ? r.json().then(function(d) { return { data: d }; }) : { data: null }; }),
            useCached ? v2CachedFetch('/stocks') : v2Fetch('/stocks').then(function(r) { return r.ok ? r.json().then(function(d) { return { data: d }; }) : { data: null }; }),
            useCached ? v2CachedFetch('/exchanges/all') : v2Fetch('/exchanges/all').then(function(r) { return r.ok ? r.json().then(function(d) { return { data: d }; }) : { data: null }; }),
            useCached ? v2CachedFetch('/nfts/all/summary') : v2Fetch('/nfts/all/summary').then(function(r) { return r.ok ? r.json().then(function(d) { return { data: d }; }) : { data: null }; }),
        ]);

        // Process prices
        if (results[0].status === 'fulfilled' && results[0].value && results[0].value.data) {
            var priceData = results[0].value.data;
            v2State.prices = priceData.prices || priceData;
        }

        // Process portfolio instant
        if (results[1].status === 'fulfilled' && results[1].value && results[1].value.data) {
            renderPortfolioHero(results[1].value.data);
        }

        // Process chart
        if (results[2].status === 'fulfilled' && results[2].value && results[2].value.data) {
            v2State.chartData = results[2].value.data;
            renderChart(results[2].value.data);
            // 7-Day Change is derived from this same response — no extra network call.
            renderWeeklyChange(results[2].value.data);
            // WQ-0385: a persisted Detail preference applies to the initial
            // 1w chart too (loadChart re-fetches with granular=true and syncs
            // the toggle button state; server caches it for 2 minutes).
            if (v2State.chartDetail && v2State.chartData.mode !== 'intraday') {
                loadChart(v2State.currentChartRange || '1w');
            }
        } else {
            renderWeeklyChange(null);
        }

        // Process tx stats
        if (results[3].status === 'fulfilled' && results[3].value && results[3].value.data) {
            renderStocksStat(results[3].value.data);
        }

        // Process exchanges
        var exchangeTotal = 0;
        if (results[4].status === 'fulfilled' && results[4].value && results[4].value.data) {
            var exData = results[4].value.data;
            if (exData.exchanges) {
                exData.exchanges.forEach(function(ex) {
                    exchangeTotal += (parseFloat(ex.total_usd) || 0);
                });
            }
        }
        setText('statExchanges', formatCurrency(exchangeTotal));

        // Process NFTs
        var nftTotal = 0;
        if (results[5].status === 'fulfilled' && results[5].value && results[5].value.data) {
            var nftData = results[5].value.data;
            if (nftData.total_value_usd !== undefined) {
                nftTotal = parseFloat(nftData.total_value_usd) || 0;
            } else if (nftData.chains) {
                Object.values(nftData.chains).forEach(function(c) { nftTotal += (parseFloat(c.total_value_usd) || 0); });
            }
            renderNftPriceStaleness(nftData.price_staleness);
        }
        setText('statNfts', formatCurrency(nftTotal));

        // ABCT-NFT-TOGGLE-20260919: caption reflecting whether the headline
        // total currently includes NFT value — fire-and-forget, doesn't block
        // the rest of the dashboard.
        renderNftInclusionCaption();

        // Load full holdings for the table (slightly delayed to prioritize above-fold)
        loadHoldings();

    } catch (err) {
        console.error('Dashboard load error:', err);
        showToast('Failed to load dashboard data', 'error');
    }
}

async function loadHoldings(refresh = false) {
    const mySeq = ++_holdingsLoadSeq;
    try {
        const url = refresh ? `${API_BASE}/portfolio/all-holdings?refresh=true` : `${API_BASE}/portfolio/all-holdings`;
        var data;
        if (typeof v2CachedFetch === 'function' && !refresh) {
            var result = await v2CachedFetch(url);
            data = result.data;
        } else {
            var response = await v2Fetch(url);
            if (!response.ok) throw new Error('Failed to load holdings');
            data = await response.json();
        }
        v2State.holdings = data.holdings || [];

        // Manual stock/ETF holdings (WQ-0384): all-holdings carries the stock
        // VALUE in its total (portfolio_positions manual_stock rows) but not a
        // row per symbol, so the dashboard table/donut silently omitted them.
        // Fetch /stocks and append the tracked ones as first-class rows.
        try {
            var stocksResp = (typeof v2CachedFetch === 'function')
                ? (await v2CachedFetch('/stocks')).data
                : (await (await v2Fetch('/stocks')).json());
            if (stocksResp && Array.isArray(stocksResp.stocks)) {
                // WQ-0386: /portfolio/all-holdings now returns stock rows
                // itself; this pass only backfills symbols the endpoint
                // missed (server merge failed / row not yet materialized),
                // so the table never shows a ticker twice.
                var _seenSyms = {};
                v2State.holdings.forEach(function (h) {
                    _seenSyms[String(h.symbol || '').toUpperCase()] = true;
                });
                stocksResp.stocks.forEach(function (s) {
                    if (s.include_in_total !== 1 || !(s.value_usd > 0)) return;
                    if (_seenSyms[String(s.symbol || '').toUpperCase()]) return;
                    v2State.holdings.push({
                        symbol: s.symbol,
                        name: s.name || s.symbol,
                        amount: s.quantity,
                        price_usd: s.price_usd,
                        value_usd: s.value_usd,
                        price_change_24h: s.change_pct || 0,
                        source: 'manual_stock',
                        blockchain: 'stocks',
                        logo_url: null,
                        description: s.description || null,
                    });
                });
            }
        } catch (e) {
            console.error('Stock holdings merge failed:', e);
        }

        // Enrich holdings with inferred blockchain and price data
        v2State.holdings.forEach(h => {
            if (!h.blockchain) {
                h.blockchain = inferBlockchain(h);
            }
            // Enrich 24h price change from /prices/all if not already present
            if (!h.price_change_24h && h.symbol) {
                const sym = h.symbol.toUpperCase();
                const priceInfo = v2State.prices[sym] || {};
                if (typeof priceInfo === 'object') {
                    h.price_change_24h = parseFloat(priceInfo.usd_24h_change) || 0;
                }
            }
        });

        // Bail if a newer loadHoldings() call has already completed.
        if (mySeq !== _holdingsLoadSeq) return;

        v2State.totalPortfolioValue = parseFloat(data.total_value_usd) || 0;

        // Reconcile hero value: all-holdings is the authoritative total.
        // Also update the breakdown stat cards proportionally if the total changed.
        const heroEl = document.getElementById('heroValue');
        if (heroEl && v2State.totalPortfolioValue > 0) {
            heroEl.textContent = formatCurrency(v2State.totalPortfolioValue);
        }

        // Recompute stat cards from actual holdings data
        reconcileStatCards();

        renderAssetsTable();
        renderPortfolioDonut();
        renderTopHoldings();
        renderPortfolioHeatmap();
    } catch (err) {
        console.error('Holdings load error:', err);
        // Fallback: try /portfolio/summary
        try {
            const resp = await v2Fetch(`${API_BASE}/portfolio/summary`);
            if (resp.ok) {
                const data = await resp.json();
                extractHoldingsFromSummary(data);
                renderAssetsTable();
                renderPortfolioDonut();
                renderTopHoldings();
            }
        } catch (e) {
            console.error('Fallback holdings also failed:', e);
        }
    }
}

function extractHoldingsFromSummary(data) {
    // Build holdings array from V1 portfolio/summary format
    // The summary has chain names as top-level keys (cardano, bitcoin, etc.)
    const holdings = [];
    const chainSymbols = {
        'cardano': { symbol: 'ADA', name: 'Cardano', balanceKey: 'total_ada' },
        'bitcoin': { symbol: 'BTC', name: 'Bitcoin', balanceKey: 'total_btc' },
        'ethereum': { symbol: 'ETH', name: 'Ethereum', balanceKey: 'total_eth' },
        'solana': { symbol: 'SOL', name: 'Solana', balanceKey: 'total_sol' },
        'polygon': { symbol: 'MATIC', name: 'Polygon', balanceKey: 'total_matic' },
        'base': { symbol: 'ETH', name: 'Base (ETH)', balanceKey: 'total_eth' },
        'algorand': { symbol: 'ALGO', name: 'Algorand', balanceKey: 'total_algo' },
        'bsc': { symbol: 'BNB', name: 'BNB Chain', balanceKey: 'total_bnb' },
        'arbitrum': { symbol: 'ETH', name: 'Arbitrum (ETH)', balanceKey: 'total_eth' },
        'avalanche': { symbol: 'AVAX', name: 'Avalanche', balanceKey: 'total_avax' },
    };

    Object.entries(chainSymbols).forEach(([chain, info]) => {
        const chainData = data[chain];
        if (!chainData) return;
        const balance = parseFloat(chainData[info.balanceKey]) || 0;
        if (balance <= 0) return;

        const priceInfo = v2State.prices[info.symbol] || {};
        const price = typeof priceInfo === 'object' ? (parseFloat(priceInfo.usd) || 0) : (parseFloat(priceInfo) || 0);
        const value = balance * price;
        holdings.push({
            symbol: info.symbol,
            name: info.name,
            blockchain: chain,
            amount: balance,
            price_usd: price,
            value_usd: value,
            price_change_24h: typeof priceInfo === 'object' ? (priceInfo.usd_24h_change || 0) : 0,
            logo_url: null,
        });
    });

    // Sum totals
    let totalValue = holdings.reduce((sum, h) => sum + (h.value_usd || 0), 0);
    v2State.holdings = holdings;
    v2State.totalPortfolioValue = totalValue || data.total_value_usd || 0;
}


// ============================================================================
// RENDERING — HERO
// ============================================================================

function renderPortfolioHero(data) {
    const total = parseFloat(data.total_usd) || parseFloat(data.total_value_usd) || parseFloat(data.total_portfolio_value) || 0;

    // Breakdown from /portfolio/instant: {chain, exchange, tracked_token, custom_token, manual_stock, staking, defi, nft}
    const bd = data.breakdown || {};
    // manual_stock (WQ-0382) counts as liquid like the other holdings.
    const liquid = (parseFloat(bd.chain) || 0) + (parseFloat(bd.exchange) || 0) + (parseFloat(bd.tracked_token) || 0) + (parseFloat(bd.custom_token) || 0) + (parseFloat(bd.manual_stock) || 0);
    const staked = (parseFloat(bd.staking) || 0) + (parseFloat(bd.defi) || 0);

    // Save breakdown for later reconciliation with all-holdings total
    v2State.instantBreakdown = bd;

    // Remove skeleton, show value
    const heroEl = document.getElementById('heroValue');
    setSafeHTML(heroEl, '');
    heroEl.textContent = formatCurrency(total);
    heroEl.classList.add('v2-blur');

    // Stats
    setText('statLiquid', formatCurrency(liquid));
    setText('statStaked', formatCurrency(staked));

    // Last updated — prefer the payload's own server timestamp, fall back to
    // "now" when it carries none. Stamp: MM/DD H:MM AM/PM TZ, device-local.
    const stampRaw = data.last_updated || data.lastUpdate;
    const stamp = stampRaw ? parseServerDate(stampRaw) : new Date();
    setText('heroLastUpdated', `Last updated: ${formatRefreshTimestamp(stamp)}`);

    // Note: 7-Day Change (heroChange / stat7dChange / stat7dPct) is NOT derived
    // from /portfolio/instant — that response never carries change_7d_usd/pct.
    // It's computed by renderWeeklyChange() from the /balance-history/data?range=1w
    // response already fetched in loadDashboard().
}


// ============================================================================
// RECONCILE STAT CARDS (Fix #1 — match breakdown to total)
// ============================================================================

function reconcileStatCards() {
    // Recompute liquid/staked/exchange/NFT from actual holdings data
    // instead of relying on /portfolio/instant which may lag behind all-holdings.
    const holdings = v2State.holdings;
    if (!holdings || holdings.length === 0) return;

    let liquid = 0;
    let staked = 0;

    holdings.forEach(h => {
        const value = parseFloat(h.value_usd) || 0;
        const source = (h.source || '').toLowerCase();
        if (source === 'staking' || source === 'defi' || source === 'defi_summary') {
            staked += value;
        } else {
            // chain, token, tracked_token, custom_token, exchange all count as liquid
            liquid += value;
        }
    });

    // Get exchange total from instant breakdown if available (more accurate)
    const bd = v2State.instantBreakdown;
    const exchangeTotal = bd ? (parseFloat(bd.exchange) || 0) : 0;
    // /portfolio/all-holdings does not carry manual stock ROWS (WQ-0382);
    // loadHoldings() appends them from /stocks (WQ-0384). If that merge ran,
    // their value is already in the holdings-based liquid above — re-add the
    // instant breakdown's manual_stock bucket only for what is still missing
    // (e.g. the /stocks fetch failed), so the total never double-counts.
    const manualStockTotal = bd ? (parseFloat(bd.manual_stock) || 0) : 0;
    const manualStockInHoldings = holdings.reduce(
        (s, h) => s + ((h.source || '').toLowerCase() === 'manual_stock' ? (parseFloat(h.value_usd) || 0) : 0), 0);
    if (manualStockInHoldings <= 0) liquid += manualStockTotal;

    // Only update if we have meaningful data
    if (liquid > 0 || staked > 0) {
        setText('statLiquid', formatCurrency(liquid));
        setText('statStaked', formatCurrency(staked));
    }
}


// ============================================================================
// RENDERING — 7-DAY CHANGE
// ============================================================================

// Computes the 7-day portfolio change (absolute + %) from the
// /balance-history/data?range=1w response already fetched for the chart in
// loadDashboard() — no separate network call. Points are ordered oldest -> newest
// (backend: ORDER BY wdb.date ASC), so the delta is last - first in the window.
function renderWeeklyChange(historyData) {
    const statEl = document.getElementById('stat7dChange');
    const pctEl = document.getElementById('stat7dPct');
    const heroEl = document.getElementById('heroChange');

    function showEmpty() {
        if (statEl) statEl.textContent = '--';
        if (pctEl) { pctEl.textContent = ''; pctEl.className = 'v2-stat-sub'; }
        if (heroEl) { setSafeHTML(heroEl, ''); heroEl.className = 'v2-hero-change'; }
    }

    const points = historyData && Array.isArray(historyData.data) ? historyData.data : [];
    if (points.length < 2) { showEmpty(); return; }

    const first = points[0];
    const last = points[points.length - 1];
    const firstValue = parseFloat(first.total_value ?? first.value);
    const lastValue = parseFloat(last.total_value ?? last.value);

    if (!isFinite(firstValue) || !isFinite(lastValue)) { showEmpty(); return; }

    const changeVal = lastValue - firstValue;
    const isPositive = changeVal >= 0;
    // Can't compute a meaningful percent off a zero/negative starting value —
    // show the dollar change only rather than dividing by zero.
    const canComputePct = firstValue > 0;
    const changePct = canComputePct ? (changeVal / firstValue) * 100 : null;

    if (statEl) statEl.textContent = formatCurrency(Math.abs(changeVal));

    if (pctEl) {
        if (canComputePct && isFinite(changePct)) {
            pctEl.textContent = `${changePct >= 0 ? '+' : ''}${changePct.toFixed(2)}%`;
            pctEl.className = `v2-stat-sub ${changePct >= 0 ? 'positive' : 'negative'}`;
        } else {
            pctEl.textContent = '';
            pctEl.className = 'v2-stat-sub';
        }
    }

    if (heroEl) {
        heroEl.className = `v2-hero-change ${isPositive ? 'positive' : 'negative'}`;
        const pctSuffix = (canComputePct && isFinite(changePct)) ? ` (${changePct >= 0 ? '+' : ''}${changePct.toFixed(2)}%)` : '';
        setSafeHTML(heroEl, `<span class="change-arrow">${isPositive ? '&#9650;' : '&#9660;'}</span> ${formatCurrency(Math.abs(changeVal))}${pctSuffix}`);
    }
}


// ============================================================================
// RENDERING — NFT INCLUSION CAPTION & PRICE STALENESS
// ============================================================================
// ABCT-NFT-TOGGLE-20260919: the headline total and history chart only
// include NFT value when the user's server-side preference is on (default
// off). This caption states which is currently in effect — copy is fixed by
// design (see /settings.html's toggle for where it's changed) and must
// reflect live state, not a static string.

async function renderNftInclusionCaption() {
    const el = document.getElementById('nftInclusionCaption');
    if (!el) return;
    try {
        const resp = await v2Fetch('/portfolio/preferences');
        if (!resp.ok) return;
        const data = await resp.json();
        el.textContent = data.include_nfts_in_total
            ? 'Includes NFTs · estimated values'
            : 'Excludes NFTs · estimated values';
    } catch (e) {
        // Leave the caption blank rather than guessing at the server's state.
        console.error('Failed to load NFT inclusion preference:', e);
    }
}

// Piece 4 of ABCT-NFT-TOGGLE-20260919: nft_floor_prices (Cardano) is sourced
// from the now-retired TapTools with no live refresh — surface its age
// instead of serving it silently. `staleness` is /nfts/all/summary's
// `price_staleness` field: {newest_fetch, oldest_fetch, days_since_update, is_stale}.
function renderNftPriceStaleness(staleness) {
    const el = document.getElementById('statNftsStale');
    if (!el) return;
    if (!staleness || staleness.days_since_update === null || staleness.days_since_update === undefined) {
        el.style.display = 'none';
        return;
    }
    const days = staleness.days_since_update;
    const label = days <= 0 ? 'Prices updated today' : `Prices ${days}d old`;
    el.textContent = label;
    el.className = `v2-stat-sub ${staleness.is_stale ? 'negative' : ''}`.trim();
    el.style.display = '';
}


// ============================================================================
// RENDERING — CHART
// ============================================================================

function renderChart(data) {
    // Hide skeleton
    const skeleton = document.getElementById('chartSkeleton');
    if (skeleton) skeleton.style.display = 'none';
    stopChainLoader('chartChainLoader');

    const canvas = document.getElementById('portfolioChart');
    if (!canvas) return;

    const ctx = canvas.getContext('2d');

    // Parse data
    let labels = [];
    let values = [];

    const isIntraday = data.mode === 'intraday';
    if (data.data && Array.isArray(data.data)) {
        data.data.forEach(point => {
            labels.push(point.date || point.timestamp || '');
            values.push(point.total_usd || point.value || point.total || 0);
        });
    } else if (data.history && Array.isArray(data.history)) {
        data.history.forEach(point => {
            labels.push(point.date || point.timestamp || '');
            values.push(point.total_usd || point.value || 0);
        });
    } else if (Array.isArray(data)) {
        data.forEach(point => {
            labels.push(point.date || point.timestamp || '');
            values.push(point.total_usd || point.value || 0);
        });
    }

    if (labels.length === 0) {
        const container = document.getElementById('chartContainer');
        setSafeHTML(container, `
            <div class="v2-empty">
                <div class="v2-empty-icon">&#128200;</div>
                <div class="v2-empty-title">No Chart Data</div>
                <div class="v2-empty-desc">Start collecting historical balance data from the Settings page to see your portfolio chart.</div>
            </div>
        `);
        return;
    }

    // Format labels
    const intradayRange = isIntraday && data.range === '24h';
    const formattedLabels = labels.map(l => {
        try {
            // Intraday points carry unix seconds; daily points a date string.
            const d = (isIntraday && typeof l === 'number') ? new Date(l * 1000) : new Date(l);
            if (isIntraday && intradayRange) {
                return d.toLocaleString('en-US', { weekday: 'short', hour: 'numeric' });
            }
            if (isIntraday) {
                return d.toLocaleString('en-US', { month: 'short', day: 'numeric', hour: 'numeric' });
            }
            return d.toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
        } catch { return l; }
    });

    // WQ-0385 detail-mode note under the chart controls.
    const noteEl = document.getElementById('chartDetailNote');
    if (noteEl) {
        if (isIntraday) {
            const excl = (data.excluded_symbols || []);
            noteEl.textContent = 'Detail: ' + (data.granularity || 'intraday') + ' live-feed estimate of current holdings' +
                (excl.length ? ' (excl. ' + excl.slice(0, 6).join(', ') + (excl.length > 6 ? '…' : '') + ')' : '');
            noteEl.style.display = '';
        } else if (data.granular_unavailable) {
            noteEl.textContent = 'Detail feed unavailable — showing daily history';
            noteEl.style.display = '';
        } else {
            noteEl.style.display = 'none';
        }
    }

    // Determine line color from CSS var
    const style = getComputedStyle(document.documentElement);
    const lineColor = style.getPropertyValue('--v2-chart-line').trim() || '#00d26a';
    const fillColor = style.getPropertyValue('--v2-chart-fill').trim() || 'rgba(0, 210, 106, 0.08)';
    const gridColor = style.getPropertyValue('--v2-chart-grid').trim() || 'rgba(255,255,255,0.04)';
    const textColor = style.getPropertyValue('--v2-chart-text').trim() || '#5a6475';

    // fx design lanes (v2-next.css): per-theme gradient line like the mobile
    // app — aurora teal->amber->ember, cypherpunk cyan->violet->pink, light
    // indigo->violet->pink — with warm/violet fill and glowing last point.
    const fxTheme = document.documentElement.getAttribute('data-theme');
    const FX_LINE_GRADIENTS = {
        aurora: ['#2dd4a7', '#f7b733', '#ff6b52'],
        cypherpunk: ['#38bdf8', '#c084fc', '#f472b6'],
        light: ['#818cf8', '#c084fc', '#f472b6'],
        lux: ['#ccff00', '#67e8f9', '#c084fc'],
        terminal: ['#00c087', '#f0b90b', '#f6465d'],
        azure: ['#2dd4bf', '#5d7af9', '#e89020'],
    };
    const FX_FILL_TOP = {
        aurora: 'rgba(247, 147, 51, 0.22)',
        cypherpunk: 'rgba(139, 92, 246, 0.22)',
        light: 'rgba(124, 111, 240, 0.18)',
        lux: 'rgba(204, 255, 0, 0.16)',
        terminal: 'rgba(0, 192, 135, 0.16)',
        azure: 'rgba(45, 212, 191, 0.16)',
    };
    const FX_ENDPOINT = {
        aurora: '#ffb347',
        cypherpunk: '#c084fc',
        light: '#7c6ff0',
        lux: '#ccff00',
        terminal: '#00c087',
        azure: '#2dd4bf',
    };
    const fxStops = FX_LINE_GRADIENTS[fxTheme];
    let strokeColor = lineColor;
    let areaColor = fillColor;
    if (fxStops && ctx.canvas && ctx.canvas.width > 0) {
        const lg = ctx.createLinearGradient(0, 0, ctx.canvas.width, 0);
        lg.addColorStop(0, fxStops[0]);
        lg.addColorStop(0.55, fxStops[1]);
        lg.addColorStop(1, fxStops[2]);
        strokeColor = lg;
        const vg = ctx.createLinearGradient(0, 0, 0, ctx.canvas.height || 300);
        vg.addColorStop(0, FX_FILL_TOP[fxTheme]);
        vg.addColorStop(1, 'rgba(0, 0, 0, 0)');
        areaColor = vg;
    }
    const isFxTheme = !!fxStops;

    // Destroy previous chart
    if (v2State.chartInstance) {
        v2State.chartInstance.destroy();
    }

    v2State.chartInstance = new Chart(ctx, {
        type: 'line',
        data: {
            labels: formattedLabels,
            datasets: [{
                data: values,
                borderColor: strokeColor,
                backgroundColor: areaColor,
                fill: true,
                // WQ-0385: straight segments in detail mode so the actual
                // fluctuation shows; smooth curve for the daily view.
                tension: isIntraday ? 0 : 0.35,
                borderWidth: 2,
                pointRadius: (scriptCtx) => {
                    if (isFxTheme && !isIntraday && scriptCtx.dataIndex === values.length - 1) return 4;
                    return isIntraday ? (values.length > 200 ? 0 : 1.5) : 0;
                },
                pointBackgroundColor: (scriptCtx) => {
                    if (isFxTheme && !isIntraday && scriptCtx.dataIndex === values.length - 1) return FX_ENDPOINT[fxTheme];
                    return strokeColor;
                },
                pointBorderColor: (scriptCtx) => {
                    if (isFxTheme && !isIntraday && scriptCtx.dataIndex === values.length - 1) return '#ffffff';
                    return 'transparent';
                },
                pointHoverRadius: 5,
                pointHoverBackgroundColor: lineColor,
                pointHoverBorderColor: '#fff',
                pointHoverBorderWidth: 2,
            }]
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            interaction: {
                mode: 'index',
                intersect: false,
            },
            plugins: {
                legend: { display: false },
                tooltip: {
                    backgroundColor: 'rgba(0,0,0,0.8)',
                    titleFont: { size: 12 },
                    bodyFont: { size: 13, weight: '600' },
                    padding: 12,
                    cornerRadius: 8,
                    displayColors: false,
                    callbacks: {
                        label: (context) => formatCurrency(context.parsed.y),
                    }
                }
            },
            scales: {
                x: {
                    grid: { color: gridColor, drawBorder: false },
                    ticks: { color: textColor, font: { size: 11 }, maxTicksLimit: 8 },
                    border: { display: false },
                },
                y: {
                    grid: { color: gridColor, drawBorder: false },
                    ticks: {
                        color: textColor,
                        font: { size: 11 },
                        callback: (val) => formatCompact(val),
                    },
                    border: { display: false },
                    beginAtZero: false,
                }
            },
            elements: {
                line: { capBezierPoints: true }
            }
        }
    });
}

async function loadChart(range) {
    v2State.currentChartRange = range;

    // Update active button (only range buttons, not the by-chain toggle)
    document.querySelectorAll('#chartRanges .v2-range-btn[data-range]').forEach(btn => {
        btn.classList.toggle('active', btn.dataset.range === range);
    });

    // WQ-0385 Smooth/Detail toggle state + availability: intraday detail
    // exists only for 24H and 1W (keyless feed granularity limit).
    // WQ-0387: unavailable ranges DISABLE the pill in place rather than
    // hiding the buttons — a header control that appears/disappears shifts
    // everything next to it (user: controls must be static).
    const detailAvailable = (range === '24h' || range === '1w');
    const detailToggle = document.getElementById('chartDetailToggle');
    if (detailToggle) {
        detailToggle.classList.toggle('v2-detail-disabled', !detailAvailable);
        detailToggle.querySelectorAll('.v2-range-btn[data-detail]').forEach(btn => {
            btn.disabled = !detailAvailable;
            // on unavailable ranges the pill sits greyed with Smooth lit
            // (the chart really is showing the daily history there)
            const isSmooth = btn.dataset.detail === '0';
            btn.classList.toggle('active',
                detailAvailable ? (isSmooth === !v2State.chartDetail) : isSmooth);
        });
    }

    // Show skeleton + chain-loading visual
    const skeleton = document.getElementById('chartSkeleton');
    if (skeleton) skeleton.style.display = 'none';
    stopChainLoader('chartChainLoader');
    startChainLoader('chartChainLoader', { width: 900, height: 300, absolute: true });

    // If by-chain mode is active, load by-chain chart instead
    if (typeof _byChainMode !== 'undefined' && _byChainMode) {
        loadByChainChart(range);
        return;
    }

    try {
        let url = `${API_BASE}/balance-history/data?range=${range}`;
        if (v2State.chartDetail && detailAvailable) url += '&granular=true';
        const response = await v2Fetch(url);
        if (response.ok) {
            const data = await response.json();
            v2State.chartData = data;
            renderChart(data);
        }
    } catch (err) {
        console.error('Chart load error:', err);
    }
}

// WQ-0385: Smooth (daily history) <-> Detail (intraday feeds) chart mode.
function setChartDetail(on) {
    // WQ-0387: the Detail pill is disabled-but-visible on ranges without
    // intraday feeds; ignore any Detail click that slips through. Smooth is
    // always clickable.
    if (on) {
        const range = v2State.currentChartRange || '1w';
        if (range !== '24h' && range !== '1w') return;
    }
    v2State.chartDetail = !!on;
    localStorage.setItem('v2_chart_detail', on ? 'true' : 'false');
    loadChart(v2State.currentChartRange || '1w');
}


// ============================================================================
// RENDERING — STOCKS STAT CARD (WQ-0385, replaced Transactions (7d))
// ============================================================================

function renderStocksStat(data) {
    const stocks = (data && data.stocks || []).filter(s => s.include_in_total === 1);
    const total = (data && data.tracked_total_usd) || 0;
    setText('statStocks', stocks.length ? formatCurrency(total) : '--');
    const chgEl = document.getElementById('statStocksChg');
    if (!chgEl) return;
    if (!stocks.length) {
        chgEl.textContent = '';
        return;
    }
    // Dollar change since previous close, summed over tracked holdings with
    // a known day change (value - value/(1+chg)).
    let chgUsd = 0, has = false;
    stocks.forEach(s => {
        if (s.change_pct == null || s.value_usd == null) return;
        const prevVal = s.value_usd / (1 + s.change_pct / 100);
        chgUsd += s.value_usd - prevVal;
        has = true;
    });
    if (!has) {
        chgEl.textContent = stocks.length + ' holding' + (stocks.length !== 1 ? 's' : '');
        chgEl.className = 'v2-stat-sub';
        return;
    }
    chgEl.textContent = (chgUsd >= 0 ? '+' : '-') + formatCurrency(Math.abs(chgUsd)) +
        ' today · ' + stocks.length + ' holding' + (stocks.length !== 1 ? 's' : '');
    chgEl.className = 'v2-stat-sub ' + (chgUsd >= 0 ? 'positive' : 'negative');
}


// ============================================================================
// RENDERING — ASSETS TABLE
// ============================================================================

function renderAssetsTable() {
    const tbody = document.getElementById('assetsTableBody');
    if (!tbody) return;
    stopChainLoader('assetsTableChainLoader');

    let holdings = [...v2State.holdings];

    // Filter zero balances
    if (!v2State.showZero) {
        holdings = holdings.filter(h => (h.value_usd || 0) > 0.01);
    }

    // Filter by text
    if (v2State.filterText) {
        const q = v2State.filterText.toLowerCase();
        holdings = holdings.filter(h =>
            (h.name || '').toLowerCase().includes(q) ||
            (h.symbol || '').toLowerCase().includes(q) ||
            (h.blockchain || '').toLowerCase().includes(q)
        );
    }

    // Sort
    holdings.sort((a, b) => {
        let va, vb;
        switch (v2State.sortCol) {
            case 'name':
                va = (a.name || a.symbol || '').toLowerCase();
                vb = (b.name || b.symbol || '').toLowerCase();
                return v2State.sortDir === 'asc' ? va.localeCompare(vb) : vb.localeCompare(va);
            case 'price':
                va = a.price_usd || 0;
                vb = b.price_usd || 0;
                break;
            case 'holdings':
                va = a.amount || 0;
                vb = b.amount || 0;
                break;
            case 'value':
                va = a.value_usd || 0;
                vb = b.value_usd || 0;
                break;
            case 'change':
                va = a.price_change_24h || a.change_24h || 0;
                vb = b.price_change_24h || b.change_24h || 0;
                break;
            case 'allocation':
                va = v2State.totalPortfolioValue > 0 ? (a.value_usd || 0) / v2State.totalPortfolioValue : 0;
                vb = v2State.totalPortfolioValue > 0 ? (b.value_usd || 0) / v2State.totalPortfolioValue : 0;
                break;
            default:
                va = a.value_usd || 0;
                vb = b.value_usd || 0;
        }
        if (typeof va === 'string') return 0;
        return v2State.sortDir === 'asc' ? va - vb : vb - va;
    });

    stopTableChainLoader(tbody);
    if (holdings.length === 0) {
        setSafeHTML(tbody, `
            <tr>
                <td colspan="7">
                    <div class="v2-empty" style="padding:32px;">
                        <div class="v2-empty-title">No assets found</div>
                        <div class="v2-empty-desc">Add wallets or exchange connections to see your portfolio here.</div>
                    </div>
                </td>
            </tr>
        `);
        return;
    }

    let html = '';
    holdings.forEach((h, idx) => {
        const value = h.value_usd || 0;
        const price = h.price_usd || 0;
        const amount = h.amount || 0;
        const change = h.price_change_24h || h.change_24h || 0;
        // Server reports unknown price / 24h change as null (never 0): show "—"
        const priceUnknown = h.price_usd == null;
        const changeUnknown = h.price_change_24h == null && h.change_24h == null;
        const alloc = v2State.totalPortfolioValue > 0 ? (value / v2State.totalPortfolioValue * 100) : 0;
        const changeClass = change >= 0 ? 'v2-value-positive' : 'v2-value-negative';
        const symbol = h.symbol || '???';
        const name = h.name || symbol;
        const chain = h.blockchain || '';

        // Logo
        let logoHtml = '';
        if (h.logo_url) {
            logoHtml = `<img src="${escapeAttr(h.logo_url)}" alt="" onerror="this.style.display='none';this.nextElementSibling.style.display='flex'"><span class="fallback" style="display:none;background:${v2SymbolColor(symbol)}">${escapeHtml(symbol.substring(0, 3))}</span>`;
        } else {
            logoHtml = `<span class="fallback" style="background:${v2SymbolColor(symbol)}">${escapeHtml(symbol.substring(0, 3))}</span>`;
        }

        html += `
            <tr data-symbol="${escapeAttr(symbol)}" data-chain="${escapeAttr(chain)}" style="cursor:pointer">
                <td>
                    <div class="v2-asset-name">
                        <div class="v2-asset-icon">${logoHtml}</div>
                        <div class="v2-asset-info">
                            <div class="name">${escapeHtml(name)}</div>
                            <div class="ticker">${escapeHtml(symbol)}${(h.source === 'manual_stock' && h.stock_id) ? ' <button class="v2-btn v2-btn-ghost v2-btn-sm v2-row-refresh" data-stock-id="' + escapeAttr(String(h.stock_id)) + '" title="Refresh this holding only (no full sync)">&#10227;</button>' : ''}${chain ? ' <span class="v2-chain-badge chain-' + escapeAttr(chain.toLowerCase()) + '">' + escapeHtml(chain) + '</span>' : ''}</div>
                        </div>
                    </div>
                </td>
                <td class="right">${priceUnknown ? '&mdash;' : formatPrice(price)}</td>
                <td class="right"><div class="v2-sparkline" id="spark_${idx}"><canvas></canvas></div></td>
                <td class="right">
                    <div class="v2-amount v2-blur">${formatAmount(amount)}</div>
                    <div class="v2-amount-sub">${escapeHtml(symbol)}</div>
                </td>
                <td class="right"><span class="v2-amount v2-blur">${formatCurrency(value)}</span></td>
                <td class="right">${changeUnknown ? '&mdash;' : `<span class="${changeClass}">${change >= 0 ? '+' : ''}${change.toFixed(2)}%</span>`}</td>
                <td class="right">${alloc.toFixed(1)}%</td>
            </tr>
        `;
    });

    setSafeHTML(tbody, html);

    // Attach click handlers after rendering (DOMPurify strips onclick on <tr> elements)
    tbody.querySelectorAll('tr[data-symbol]').forEach(row => {
        row.addEventListener('click', () => {
            openAssetDetail(row.dataset.symbol, row.dataset.chain || '');
        });
    });

    // Per-holding refresh (stocks): refresh ONE row server-side, then reload
    // the dashboard numbers. Does not trigger the full SYNC.
    tbody.querySelectorAll('.v2-row-refresh').forEach(btn => {
        btn.addEventListener('click', async (e) => {
            e.stopPropagation();
            btn.disabled = true;
            try {
                const resp = await v2Fetch(`${API_BASE}/stocks/${encodeURIComponent(btn.dataset.stockId)}/refresh`, { method: 'POST' });
                if (!resp.ok) throw new Error('refresh failed');
                if (typeof V2_CACHE !== 'undefined') {
                    ['/portfolio', '/stocks'].forEach(p => V2_CACHE.clearByPrefix(p));
                }
                await loadDashboard();
            } catch (err) {
                console.error('Per-holding refresh failed:', err);
                showToast('Refresh failed', 'error');
                btn.disabled = false;
            }
        });
    });

    // Attach chain badge click handlers for blockchain breakdown modal
    tbody.querySelectorAll('.v2-chain-badge').forEach(badge => {
        badge.style.cursor = 'pointer';
        badge.addEventListener('click', (e) => {
            e.stopPropagation(); // Don't trigger the row click
            const chain = badge.textContent.trim().toLowerCase();
            if (chain && typeof openChainBreakdown === 'function') {
                openChainBreakdown(chain);
            }
        });
    });

    // Render sparklines after table is in DOM
    requestAnimationFrame(() => {
        holdings.forEach((h, idx) => {
            renderSparkline(idx, h.price_change_24h || h.change_24h || 0);
        });
        // Real 7d data replaces the placeholders when it arrives
        loadRealSparklines(holdings);
    });

    // Apply column visibility settings
    if (typeof applyColumnVisibility === 'function') {
        applyColumnVisibility();
    }
}

// Per-symbol chip colors for asset rows (mobile-app look): known brands use
// their color, anything else gets a deterministic hue from the symbol hash.
const V2_SYMBOL_COLORS = {
    BTC: '#f7931a', ETH: '#627eea', ADA: '#2a6fbe', SOL: '#9945ff',
    XRP: '#23292f', DOGE: '#c2a633', ADA2: '#2a6fbe', DOT: '#e6007a',
    MATIC: '#8247e5', AVAX: '#e84142', LINK: '#2a5ada', LTC: '#345d9d',
    UNI: '#ff007a', ATOM: '#2e3148', XLM: '#14b6e7', ICP: '#3b00b9',
    FIL: '#0090ff', ETC: '#328332', HBAR: '#000000', VET: '#15bdff',
    ALGO: '#000000', AAVE: '#b6509e', SUSHI: '#fa52a0', CRV: '#d16027',
    COMP: '#00d395', MKR: '#1aab9b', SNX: '#5fc9c3', YFI: '#006ae3',
    MSTR: '#e8412c', TSLA: '#cc0000', AAPL: '#555555', NVDA: '#76b900',
    AMZN: '#ff9900', GOOGL: '#4285f4', MSFT: '#00a4ef', META: '#0668e1',
};

function v2SymbolColor(symbol) {
    const sym = (symbol || '').toUpperCase();
    if (V2_SYMBOL_COLORS[sym]) return V2_SYMBOL_COLORS[sym];
    let hash = 0;
    for (let i = 0; i < sym.length; i++) hash = (hash * 31 + sym.charCodeAt(i)) >>> 0;
    return `hsl(${hash % 360} 65% 42%)`;
}


// Table loading visual: chain propagation inside a table span (WQ-0391)
function startTableChainLoader(tbody, colSpan, height) {
    if (!tbody) return;
    stopTableChainLoader(tbody);
    const wrap = document.createElement('tr');
    wrap.className = 'chain-loader-tr';
    wrap.innerHTML = '<td colspan="' + colSpan + '" style="border:none;padding:0;"></td>';
    tbody.insertBefore(wrap, tbody.firstChild);
    const host = wrap.querySelector('td');
    const canvas = document.createElement('canvas');
    canvas.id = 'tableChainLoader_' + (tbody.id || 'x');
    canvas.style.cssText = 'width:100%;height:' + (height || 160) + 'px;display:block;';
    host.appendChild(canvas);
    startChainLoader(canvas.id, { width: host.clientWidth || 600, height: height || 160 });
    tbody.__chainLoaderTr = wrap;
}

function stopTableChainLoader(tbody) {
    if (tbody && tbody.__chainLoaderTr) {
        const c = tbody.__chainLoaderTr.querySelector('canvas');
        if (c) stopChainLoader(c.id);
        tbody.__chainLoaderTr.remove();
        tbody.__chainLoaderTr = null;
    }
}

function renderSparkline(idx, change) {
    const container = document.getElementById(`spark_${idx}`);
    if (!container) return;
    const canvas = container.querySelector('canvas');
    if (!canvas) return;

    const ctx = canvas.getContext('2d');
    canvas.width = 80;
    canvas.height = 32;

    // Generate pseudo-sparkline from change direction
    const points = 20;
    const data = [];
    let y = 16;
    for (let i = 0; i < points; i++) {
        y += (Math.random() - 0.45 + (change > 0 ? 0.1 : -0.1)) * 3;
        y = Math.max(4, Math.min(28, y));
        data.push(y);
    }
    // Ensure end reflects direction
    if (change > 0) data[points - 1] = Math.min(8, data[points - 1]);
    else if (change < 0) data[points - 1] = Math.max(24, data[points - 1]);

    const style = getComputedStyle(document.documentElement);
    const color = change >= 0
        ? (style.getPropertyValue('--v2-accent').trim() || '#00d26a')
        : (style.getPropertyValue('--v2-red').trim() || '#ff5252');

    ctx.clearRect(0, 0, 80, 32);
    ctx.beginPath();
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.5;
    ctx.lineJoin = 'round';

    const step = 80 / (points - 1);
    data.forEach((val, i) => {
        if (i === 0) ctx.moveTo(0, val);
        else ctx.lineTo(i * step, val);
    });
    ctx.stroke();
}

// Real 7d sparkline from /prices/sparklines data (WQ-0390)
function renderSparklineFromData(idx, series) {
    const container = document.getElementById(`spark_${idx}`);
    if (!container) return;
    const canvas = container.querySelector('canvas');
    if (!canvas || !series || series.length < 3) return;

    const ctx = canvas.getContext('2d');
    canvas.width = 80;
    canvas.height = 32;

    const W = 80, H = 32, PAD = 2;
    const min = Math.min(...series), max = Math.max(...series);
    const range = (max - min) || 1;
    const step = (W - PAD * 2) / (series.length - 1);
    const yFor = (v) => PAD + (1 - (v - min) / range) * (H - PAD * 2);

    const style = getComputedStyle(document.documentElement);
    const up = series[series.length - 1] >= series[0];
    const color = up
        ? (style.getPropertyValue('--v2-accent').trim() || '#00d26a')
        : (style.getPropertyValue('--v2-red').trim() || '#ff5252');

    ctx.clearRect(0, 0, W, H);
    // Fill under the line
    ctx.beginPath();
    series.forEach((v, i) => {
        const x = PAD + i * step, y = yFor(v);
        if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    });
    ctx.lineTo(W - PAD, H - PAD); ctx.lineTo(PAD, H - PAD); ctx.closePath();
    ctx.fillStyle = up ? 'rgba(0, 210, 106, 0.10)' : 'rgba(255, 82, 82, 0.10)';
    ctx.fill();
    // Line
    ctx.beginPath();
    series.forEach((v, i) => {
        const x = PAD + i * step, y = yFor(v);
        if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    });
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.5;
    ctx.lineJoin = 'round';
    ctx.stroke();
}

// Batch-fetch real sparklines for the holdings table and redraw (fire & forget)
let _sparklinesInFlight = false;
// Heatmap theme state (set by _getHeatmapColor)
let _lastHeatmapNeutral = null;
let _lastHeatmapAccent = null;
async function loadRealSparklines(holdings) {
    if (_sparklinesInFlight) return;
    const symbols = [...new Set(
        holdings.map(h => (h.symbol || '').toUpperCase()).filter(Boolean)
    )].slice(0, 60);
    if (!symbols.length) return;
    _sparklinesInFlight = true;
    try {
        const resp = await v2Fetch(`${API_BASE}/prices/sparklines`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ symbols })
        });
        if (!resp.ok) throw new Error('sparklines HTTP ' + resp.status);
        const data = await resp.json();
        v2State.sparklines = data.sparklines || {};
        v2State.holdings.forEach((h, idx) => {
            const pts = v2State.sparklines[(h.symbol || '').toUpperCase()];
            if (pts && pts.length > 2) renderSparklineFromData(idx, pts);
        });
    } catch (e) {
        console.warn('Real sparklines unavailable, keeping placeholder lines:', e);
    } finally {
        _sparklinesInFlight = false;
    }
}


// ============================================================================
// SORTING
// ============================================================================

function sortAssets(col) {
    if (v2State.sortCol === col) {
        v2State.sortDir = v2State.sortDir === 'asc' ? 'desc' : 'asc';
    } else {
        v2State.sortCol = col;
        v2State.sortDir = 'desc';
    }

    // Update header UI
    document.querySelectorAll('.v2-table th').forEach(th => {
        th.classList.toggle('sorted', th.dataset.col === col);
        const icon = th.querySelector('.sort-icon');
        if (icon && th.dataset.col === col) {
            setSafeHTML(icon, v2State.sortDir === 'asc' ? '&#9650;' : '&#9660;');
        }
    });

    renderAssetsTable();
}

function filterAssets() {
    v2State.filterText = document.getElementById('assetFilter').value;
    renderAssetsTable();
}

function toggleZeroBalances() {
    v2State.showZero = document.getElementById('showZeroToggle').checked;
    renderAssetsTable();
}


// ============================================================================
// ASSET DETAIL MODAL
// ============================================================================

// Asset detail modal state
let _v2AssetChartInstance = null;
let _v2AssetTimeframe = '7D';
let _v2AssetCurrentSymbol = null;
let _v2AssetCurrentCgId = null;

async function openAssetDetail(symbol, blockchain) {
    const overlay = document.getElementById('assetModalOverlay');
    const modal = document.getElementById('assetModal');
    const title = document.getElementById('assetModalTitle');
    const body = document.getElementById('assetModalBody');

    _v2AssetCurrentSymbol = symbol;
    _v2AssetCurrentCgId = null;
    _v2AssetTimeframe = '7D';

    title.textContent = symbol;
    setSafeHTML(body, '<div style="text-align:center;padding:40px;"><div class="v2-skeleton v2-skeleton-chart" style="height:200px;"></div></div>');

    overlay.classList.add('open');
    modal.classList.add('open');

    // Find holding data from v2State for instant display
    const holding = v2State.holdings.find(h =>
        (h.symbol || '').toUpperCase() === symbol.toUpperCase() &&
        (!blockchain || (h.blockchain || '').toLowerCase() === blockchain.toLowerCase())
    );

    try {
        // Fetch asset detail and chart data in parallel
        const [detailResp, chartResp] = await Promise.allSettled([
            v2Fetch(`${API_BASE}/portfolio/asset-detail?symbol=${encodeURIComponent(symbol)}`),
            v2Fetch(`${API_BASE}/portfolio/charts/asset?symbol=${encodeURIComponent(symbol)}&timeframe=7D`),
        ]);

        let detailData = null;
        let chartData = null;

        if (detailResp.status === 'fulfilled' && detailResp.value.ok) {
            detailData = await detailResp.value.json();
            if (detailData.coingecko_id) _v2AssetCurrentCgId = detailData.coingecko_id;
        }
        if (chartResp.status === 'fulfilled' && chartResp.value.ok) {
            chartData = await chartResp.value.json();
            if (chartData.coingecko_id) _v2AssetCurrentCgId = chartData.coingecko_id;
        }

        renderAssetModal(detailData, chartData, symbol, blockchain, holding);
    } catch (err) {
        setSafeHTML(body, '<div class="v2-empty"><div class="v2-empty-title">Error loading details</div></div>');
    }
}

function renderAssetModal(data, chartData, symbol, blockchain, holding) {
    const body = document.getElementById('assetModalBody');
    const title = document.getElementById('assetModalTitle');

    const d = data || {};
    const name = d.name || symbol;
    const rank = d.market_cap_rank ? `#${d.market_cap_rank}` : '';
    title.textContent = `${name} (${symbol})${rank ? '  ' + rank : ''}`;

    const price = parseFloat(d.current_price) || parseFloat(d.price_usd) || 0;
    const change24h = parseFloat(d.price_change_24h) || 0;
    const change1h = parseFloat(d.price_change_1h) || 0;
    const change7d = parseFloat(d.price_change_7d) || 0;
    const change30d = parseFloat(d.price_change_30d) || 0;
    const marketCap = parseFloat(d.market_cap) || 0;
    const volume24h = parseFloat(d.total_volume) || 0;
    const high24h = parseFloat(d.high_24h) || 0;
    const low24h = parseFloat(d.low_24h) || 0;

    // Holdings from local state
    const holdAmt = holding ? parseFloat(holding.amount) || 0 : 0;
    const holdValue = holding ? parseFloat(holding.value_usd) || (holdAmt * price) : 0;

    // Supply
    const circSupply = parseFloat(d.circulating_supply) || 0;
    const totalSupply = parseFloat(d.total_supply) || 0;
    const maxSupply = parseFloat(d.max_supply) || 0;
    const supplyPct = (maxSupply || totalSupply) > 0 ? Math.min((circSupply / (maxSupply || totalSupply)) * 100, 100) : 0;

    // ATH/ATL
    const ath = parseFloat(d.ath) || 0;
    const athDate = d.ath_date ? new Date(d.ath_date).toLocaleDateString() : '';
    const athChangePct = parseFloat(d.ath_change_pct) || 0;
    const atl = parseFloat(d.atl) || 0;
    const atlDate = d.atl_date ? new Date(d.atl_date).toLocaleDateString() : '';
    const atlChangePct = parseFloat(d.atl_change_pct) || 0;

    // Description
    const description = d.description || '';

    // Image
    const imgHtml = d.image ? `<img src="${escapeAttr(d.image)}" alt="" style="width:48px;height:48px;border-radius:50%;margin-right:12px;" onerror="this.style.display='none'">` : '';

    function changePill(label, val) {
        const v = parseFloat(val) || 0;
        const cls = v > 0 ? 'v2-value-positive' : v < 0 ? 'v2-value-negative' : '';
        return `<div class="v2-change-pill ${cls}" style="display:inline-flex;align-items:center;gap:4px;padding:4px 10px;border-radius:6px;font-size:11px;font-weight:600;background:${v > 0 ? 'rgba(0,210,106,0.12)' : v < 0 ? 'rgba(255,82,82,0.12)' : 'rgba(255,255,255,0.05)'};margin-right:6px;">
            <span style="font-size:10px;color:var(--v2-text-muted)">${escapeHtml(label)}</span>
            <span>${v > 0 ? '+' : ''}${v.toFixed(2)}%</span>
        </div>`;
    }

    let html = '';

    // Header row with image, price, and change pills
    html += `<div style="display:flex;align-items:center;margin-bottom:16px;">
        ${imgHtml}
        <div>
            <div style="font-size:24px;font-weight:700;color:var(--v2-text-heading)">${formatPrice(price)}</div>
            <div class="v2-stat-sub ${change24h >= 0 ? 'positive' : 'negative'}" style="font-size:13px">${change24h >= 0 ? '+' : ''}${change24h.toFixed(2)}% (24h)</div>
        </div>
    </div>`;

    // Price change pills
    html += `<div style="display:flex;flex-wrap:wrap;gap:4px;margin-bottom:16px;">
        ${changePill('1h', change1h)}
        ${changePill('24h', change24h)}
        ${changePill('7d', change7d)}
        ${changePill('30d', change30d)}
    </div>`;

    // Chart with timeframe buttons
    html += `<div style="margin-bottom:16px;">
        <div style="display:flex;justify-content:flex-end;gap:4px;margin-bottom:8px;" id="assetChartTimeframes">
            <button class="v2-range-btn" data-tf="1D">1D</button>
            <button class="v2-range-btn active" data-tf="7D">7D</button>
            <button class="v2-range-btn" data-tf="1M">1M</button>
            <button class="v2-range-btn" data-tf="3M">3M</button>
            <button class="v2-range-btn" data-tf="1Y">1Y</button>
        </div>
        <div style="height:200px;position:relative;background:var(--v2-bg-card);border-radius:var(--v2-radius-md);overflow:hidden;">
            <canvas id="assetDetailChart"></canvas>
        </div>
    </div>`;

    // Holdings row
    if (holdAmt > 0) {
        html += `<div class="v2-stat-card" style="margin-bottom:16px;">
            <div class="v2-stat-label">Your Holdings</div>
            <div style="display:flex;justify-content:space-between;align-items:baseline;">
                <div class="v2-stat-value v2-blur" style="font-size:18px">${formatCurrency(holdValue)}</div>
                <div class="v2-stat-sub v2-blur">${formatAmount(holdAmt)} ${escapeHtml(symbol)}</div>
            </div>
        </div>`;
    }

    // Market data grid
    html += `<div style="display:grid;grid-template-columns:1fr 1fr 1fr 1fr;gap:12px;margin-bottom:16px;">
        <div class="v2-stat-card" style="padding:10px;">
            <div class="v2-stat-label" style="font-size:10px;">Market Cap</div>
            <div style="font-size:13px;font-weight:600;color:var(--v2-text-heading)">${marketCap > 0 ? formatCompact(marketCap) : '--'}</div>
        </div>
        <div class="v2-stat-card" style="padding:10px;">
            <div class="v2-stat-label" style="font-size:10px;">24h Volume</div>
            <div style="font-size:13px;font-weight:600;color:var(--v2-text-heading)">${volume24h > 0 ? formatCompact(volume24h) : '--'}</div>
        </div>
        <div class="v2-stat-card" style="padding:10px;">
            <div class="v2-stat-label" style="font-size:10px;">24h High</div>
            <div style="font-size:13px;font-weight:600;color:var(--v2-text-heading)">${high24h > 0 ? formatPrice(high24h) : '--'}</div>
        </div>
        <div class="v2-stat-card" style="padding:10px;">
            <div class="v2-stat-label" style="font-size:10px;">24h Low</div>
            <div style="font-size:13px;font-weight:600;color:var(--v2-text-heading)">${low24h > 0 ? formatPrice(low24h) : '--'}</div>
        </div>
    </div>`;

    // Supply bar
    if (circSupply > 0 || totalSupply > 0) {
        html += `<div class="v2-stat-card" style="padding:12px;margin-bottom:16px;">
            <div class="v2-stat-label" style="margin-bottom:8px;">Supply</div>
            <div style="height:8px;background:var(--v2-bg-input);border-radius:4px;overflow:hidden;margin-bottom:8px;">
                <div style="height:100%;width:${supplyPct.toFixed(1)}%;background:var(--v2-accent);border-radius:4px;transition:width 0.3s;"></div>
            </div>
            <div style="display:flex;justify-content:space-between;font-size:11px;color:var(--v2-text-muted);">
                <span>Circulating: ${formatCompact(circSupply).replace('$', '')}</span>
                <span>${(maxSupply || totalSupply) > 0 ? 'Max: ' + formatCompact(maxSupply || totalSupply).replace('$', '') : 'Max: unlimited'}</span>
            </div>
        </div>`;
    }

    // ATH / ATL
    if (ath > 0 || atl > 0) {
        html += `<div style="display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:16px;">`;
        if (ath > 0) {
            html += `<div class="v2-stat-card" style="padding:10px;">
                <div class="v2-stat-label" style="font-size:10px;">All-Time High</div>
                <div style="font-size:14px;font-weight:700;color:var(--v2-text-heading)">${formatPrice(ath)}</div>
                <div style="font-size:11px;color:var(--v2-text-muted)">${athDate}</div>
                <div class="v2-value-negative" style="font-size:11px;font-weight:600;">${athChangePct.toFixed(1)}% from ATH</div>
            </div>`;
        }
        if (atl > 0) {
            html += `<div class="v2-stat-card" style="padding:10px;">
                <div class="v2-stat-label" style="font-size:10px;">All-Time Low</div>
                <div style="font-size:14px;font-weight:700;color:var(--v2-text-heading)">${formatPrice(atl)}</div>
                <div style="font-size:11px;color:var(--v2-text-muted)">${atlDate}</div>
                <div class="v2-value-positive" style="font-size:11px;font-weight:600;">+${atlChangePct.toFixed(1)}% from ATL</div>
            </div>`;
        }
        html += `</div>`;
    }

    // Chain badge
    if (blockchain) {
        html += `<div style="font-size:12px;color:var(--v2-text-muted);margin-bottom:12px;">Chain: <span class="v2-chain-badge chain-${escapeAttr(blockchain.toLowerCase())}">${escapeHtml(blockchain)}</span></div>`;
    }

    // Description
    if (description) {
        html += `<div class="v2-stat-card" style="padding:12px;">
            <div class="v2-stat-label" style="margin-bottom:6px;">About</div>
            <div style="font-size:12px;line-height:1.6;color:var(--v2-text-secondary);max-height:80px;overflow:hidden;">${escapeHtml(description)}</div>
        </div>`;
    }

    setSafeHTML(body, html);

    // Attach timeframe button handlers
    const tfContainer = document.getElementById('assetChartTimeframes');
    if (tfContainer) {
        tfContainer.querySelectorAll('.v2-range-btn').forEach(btn => {
            btn.addEventListener('click', () => {
                _v2AssetTimeframe = btn.dataset.tf;
                tfContainer.querySelectorAll('.v2-range-btn').forEach(b => b.classList.toggle('active', b.dataset.tf === _v2AssetTimeframe));
                loadAssetModalChart(symbol, _v2AssetTimeframe);
            });
        });
    }

    // Render chart
    if (chartData && chartData.data && chartData.data.length > 0) {
        renderAssetModalChart(chartData.data);
    } else {
        // Try rendering with empty state
        const canvas = document.getElementById('assetDetailChart');
        if (canvas) {
            const parent = canvas.parentElement;
            setSafeHTML(parent, '<div style="display:flex;align-items:center;justify-content:center;height:100%;color:var(--v2-text-muted);font-size:12px;">No chart data available</div>');
        }
    }
}

function renderAssetModalChart(dataPoints) {
    const canvas = document.getElementById('assetDetailChart');
    if (!canvas || typeof Chart === 'undefined') return;

    // Destroy previous instance
    if (_v2AssetChartInstance) {
        _v2AssetChartInstance.destroy();
        _v2AssetChartInstance = null;
    }

    const labels = dataPoints.map(p => {
        try {
            // TradingView format: {time: unix_seconds, value: price}
            const ts = p.time || p.date || p.timestamp;
            const d = typeof ts === 'number' ? new Date(ts * 1000) : new Date(ts);
            return d.toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
        } catch { return ''; }
    });
    const values = dataPoints.map(p => parseFloat(p.value) || parseFloat(p.price) || 0);

    const style = getComputedStyle(document.documentElement);
    const lineColor = style.getPropertyValue('--v2-chart-line').trim() || '#00d26a';
    const fillColor = style.getPropertyValue('--v2-chart-fill').trim() || 'rgba(0, 210, 106, 0.08)';
    const gridColor = style.getPropertyValue('--v2-chart-grid').trim() || 'rgba(255,255,255,0.04)';
    const textColor = style.getPropertyValue('--v2-chart-text').trim() || '#5a6475';

    const ctx = canvas.getContext('2d');
    _v2AssetChartInstance = new Chart(ctx, {
        type: 'line',
        data: {
            labels,
            datasets: [{
                data: values,
                borderColor: lineColor,
                backgroundColor: fillColor,
                fill: true,
                tension: 0.35,
                borderWidth: 2,
                pointRadius: 0,
                pointHoverRadius: 4,
                pointHoverBackgroundColor: lineColor,
            }]
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            interaction: { mode: 'index', intersect: false },
            plugins: {
                legend: { display: false },
                tooltip: {
                    backgroundColor: 'rgba(0,0,0,0.85)',
                    bodyFont: { size: 13, weight: '600' },
                    padding: 10,
                    cornerRadius: 6,
                    displayColors: false,
                    callbacks: { label: (ctx) => formatPrice(ctx.parsed.y) }
                }
            },
            scales: {
                x: { grid: { color: gridColor, drawBorder: false }, ticks: { color: textColor, font: { size: 10 }, maxTicksLimit: 6 }, border: { display: false } },
                y: { grid: { color: gridColor, drawBorder: false }, ticks: { color: textColor, font: { size: 10 }, callback: (val) => formatCompact(val) }, border: { display: false }, beginAtZero: false }
            }
        }
    });
}

async function loadAssetModalChart(symbol, timeframe) {
    const canvas = document.getElementById('assetDetailChart');
    if (!canvas) return;

    const params = new URLSearchParams({ symbol, timeframe });
    if (_v2AssetCurrentCgId) params.set('coingecko_id', _v2AssetCurrentCgId);

    try {
        const response = await v2Fetch(`${API_BASE}/portfolio/charts/asset?${params}`);
        if (response.ok) {
            const data = await response.json();
            if (data.data && data.data.length > 0) {
                renderAssetModalChart(data.data);
            }
        }
    } catch (e) {
        console.warn('[AssetDetail] Chart data fetch failed:', e);
    }
}

function closeAssetModal() {
    document.getElementById('assetModalOverlay').classList.remove('open');
    document.getElementById('assetModal').classList.remove('open');
    if (_v2AssetChartInstance) {
        _v2AssetChartInstance.destroy();
        _v2AssetChartInstance = null;
    }
    _v2AssetCurrentSymbol = null;
    _v2AssetCurrentCgId = null;
}


// ============================================================================
// SIDEBAR
// ============================================================================

function toggleSidebar() {
    const sidebar = document.getElementById('v2Sidebar');
    const layout = document.getElementById('v2Layout');
    sidebar.classList.toggle('collapsed');
    layout.classList.toggle('sidebar-collapsed');
    v2State.sidebarCollapsed = sidebar.classList.contains('collapsed');
    localStorage.setItem('v2_sidebar_collapsed', v2State.sidebarCollapsed);

    // Collapse must collapse even with the cursor still on the rail: drop any
    // hover-open state and suppress hover-expand until the pointer leaves.
    if (v2State.sidebarCollapsed) {
        sidebar.classList.remove('hover-open');
        window.__railSuppressHover = true;
    } else {
        window.__railSuppressHover = false;
    }

    // Redraw chart after sidebar animation
    setTimeout(() => {
        if (v2State.chartInstance) {
            v2State.chartInstance.resize();
        }
    }, 350);
}

function setActiveNav() {
    const path = window.location.pathname;
    document.querySelectorAll('.v2-nav-item').forEach(item => {
        const href = item.getAttribute('href');
        if (href === path || (path === '/next' && href === '/next/') || (path === '/next/' && href === '/next/')) {
            item.classList.add('active');
        } else {
            item.classList.remove('active');
        }
    });
}


// ============================================================================
// THEME
// ============================================================================

// Themes available in the /next design lane (see v2-next.css). Anything else
// found in localStorage is stale (retired theme) and maps to the lane default.
const V2_THEME_WHITELIST = ['aurora', 'cypherpunk', 'light', 'lux', 'terminal', 'azure'];

function loadSavedTheme() {
    // Two lanes: root "/" renders the shipped design (dark-mode) until a
    // milestone is promoted; /next/* runs the fx themes and defaults to azure
    // (Chris's chosen direction). An explicit saved theme (whitelisted) wins.
    const saved = localStorage.getItem('theme');
    let theme;
    if (window.location.pathname.startsWith('/next')) {
        theme = (saved && V2_THEME_WHITELIST.includes(saved)) ? saved : 'azure';
    } else {
        theme = 'dark-mode';
    }
    document.documentElement.setAttribute('data-theme', theme);
    applyBrandLogo(theme);
    const select = document.getElementById('v2ThemeSelect');
    if (select) select.value = theme;
}

// Brand logo per theme (matches the multi-theme brand identity sheet)
const V2_THEME_LOGOS = {
    'dark-mode': '/static/logos/abct-logo-dark.png',
    aurora: '/static/logos/abct-logo-amber.png',
    cypherpunk: '/static/logos/abct-logo-violet.png',
    light: '/static/logos/abct-logo-light.png',
    lux: '/static/logos/abct-logo-violet.png',
    terminal: '/static/logos/abct-logo-teal.png',
    azure: '/static/logos/abct-logo-teal.png',
};

function applyBrandLogo(theme) {
    const img = document.getElementById('v2LogoIcon');
    if (img && V2_THEME_LOGOS[theme]) {
        img.src = V2_THEME_LOGOS[theme] + '?v=20261125b';
    }
}

function changeTheme(theme) {
    document.documentElement.setAttribute('data-theme', theme);
    applyBrandLogo(theme);
    localStorage.setItem('theme', theme);

    // Redraw chart with new colors
    if (v2State.chartData) {
        setTimeout(() => renderChart(v2State.chartData), 100);
    }

    // Re-render sparklines
    if (v2State.holdings.length > 0) {
        setTimeout(() => {
            v2State.holdings.forEach((h, idx) => {
                renderSparkline(idx, h.price_change_24h || h.change_24h || 0);
            });
        }, 150);
    }
}


// ============================================================================
// USER MENU
// ============================================================================

function toggleUserMenu() {
    const dropdown = document.getElementById('userDropdown');
    dropdown.classList.toggle('open');
}

// Close user menu on click outside
document.addEventListener('click', (e) => {
    const menu = document.querySelector('.v2-user-menu');
    const dropdown = document.getElementById('userDropdown');
    if (menu && dropdown && !menu.contains(e.target)) {
        dropdown.classList.remove('open');
    }
});


// ============================================================================
// PRIVACY MODE
// ============================================================================

function togglePrivacy() {
    v2State.privacyMode = !v2State.privacyMode;
    localStorage.setItem('v2_privacy', v2State.privacyMode);
    document.body.classList.toggle('privacy-mode', v2State.privacyMode);
    showToast(v2State.privacyMode ? 'Privacy mode enabled' : 'Privacy mode disabled', 'success');
}


// ============================================================================
// SYNC ALL
// ============================================================================

async function syncAll() {
    const btn = document.getElementById('syncAllBtn');
    btn.classList.add('syncing');
    btn.disabled = true;
    showToast('Syncing all data...', 'success');

    // Clear portfolio/holdings caches only — preserve price/market caches
    if (typeof V2_CACHE !== 'undefined') {
        ['/portfolio', '/holdings', '/balance-history', '/transactions', '/exchanges', '/nfts', '/defi', '/wallets', '/spam', '/search'].forEach(prefix => {
            V2_CACHE.clearByPrefix(prefix);
        });
    }

    try {
        // 1. Single consolidated refresh call — clears caches, fetches fresh
        //    chain + exchange data, writes positions, returns instant totals.
        //    This replaces the old pattern of 3 separate refresh GETs.
        let instantData = null;
        try {
            const refreshResp = await v2Fetch(`${API_BASE}/portfolio/refresh`, { method: 'POST' });
            if (refreshResp.ok) {
                instantData = await refreshResp.json();
                // Update hero immediately with fresh data
                if (instantData.has_positions) {
                    renderPortfolioHero(instantData);
                }
            }
        } catch (e) {
            console.warn('[Sync] POST /portfolio/refresh failed:', e);
        }

        // 2. Refresh DeFi + NFTs in parallel (not covered by /portfolio/refresh)
        const [pricesRes, defiRes, nftRes, historyRes, stocksRes] = await Promise.allSettled([
            v2Fetch(`${API_BASE}/prices/all`),
            v2Fetch(`${API_BASE}/defi/summary?refresh=true`),
            v2Fetch(`${API_BASE}/nfts/all/summary`),
            v2Fetch(`${API_BASE}/balance-history/data?range=${v2State.currentChartRange || '1w'}`),
            v2Fetch(`${API_BASE}/stocks`),
        ]);

        // Process prices
        if (pricesRes.status === 'fulfilled' && pricesRes.value.ok) {
            const data = await pricesRes.value.json();
            v2State.prices = data.prices || data;
        }

        // Process exchange total from instantData breakdown (already fetched)
        if (instantData && instantData.breakdown) {
            setText('statExchanges', formatCurrency(instantData.breakdown.exchange || 0));
        }

        // Process NFTs
        let nftTotal = 0;
        if (nftRes.status === 'fulfilled' && nftRes.value.ok) {
            const data = await nftRes.value.json();
            if (data.total_value_usd !== undefined) {
                nftTotal = data.total_value_usd;
            } else if (data.chains) {
                Object.values(data.chains).forEach(c => { nftTotal += (c.total_value_usd || 0); });
            }
        }
        setText('statNfts', formatCurrency(nftTotal));

        // Process chart
        if (historyRes.status === 'fulfilled' && historyRes.value.ok) {
            const data = await historyRes.value.json();
            v2State.chartData = data;
            renderChart(data);
        }

        // Process stocks stat card
        if (stocksRes.status === 'fulfilled' && stocksRes.value.ok) {
            const data = await stocksRes.value.json();
            renderStocksStat(data);
        }

        // 3. Refresh full holdings (uses fresh caches from step 1)
        await loadHoldings(true);

        showToast('Sync complete', 'success');
    } catch (err) {
        console.error('Sync error:', err);
        showToast('Sync failed', 'error');
    } finally {
        btn.classList.remove('syncing');
        btn.disabled = false;
    }
}


// ============================================================================
// SEARCH — Global Search with Dropdown
// ============================================================================

let _searchDebounce = null;
let _searchAbortController = null;

function initGlobalSearch() {
    const input = document.getElementById('globalSearch');
    const resultsEl = document.getElementById('searchResults');
    if (!input || !resultsEl) return;

    input.addEventListener('input', () => {
        const q = input.value.trim();
        if (q.length < 2) {
            resultsEl.style.display = 'none';
            return;
        }
        clearTimeout(_searchDebounce);
        _searchDebounce = setTimeout(() => runGlobalSearch(q), 300);
    });

    input.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') {
            resultsEl.style.display = 'none';
            input.blur();
        }
    });

    // Close on outside click
    document.addEventListener('click', (e) => {
        if (!e.target.closest('.v2-search')) {
            resultsEl.style.display = 'none';
        }
    });

    // Cmd/Ctrl+K shortcut
    document.addEventListener('keydown', (e) => {
        if ((e.ctrlKey || e.metaKey) && e.key === 'k') {
            e.preventDefault();
            input.focus();
        }
    });
}

async function runGlobalSearch(query) {
    const resultsEl = document.getElementById('searchResults');
    if (!resultsEl) return;

    resultsEl.style.display = 'block';
    setSafeHTML(resultsEl, '<div style="padding:16px;text-align:center;color:var(--v2-text-muted);font-size:12px;">Searching...</div>');

    // Search pages locally
    const pageIndex = [
        { name: 'Dashboard', url: '/next/', keywords: ['home', 'portfolio', 'overview'] },
        { name: 'Assets', url: '/next/assets', keywords: ['tokens', 'holdings', 'wallets'] },
        { name: 'NFTs', url: '/next/nfts', keywords: ['collectibles', 'nft'] },
        { name: 'DeFi & Staking', url: '/next/defi', keywords: ['defi', 'staking', 'governance'] },
        { name: 'Exchanges', url: '/next/exchanges', keywords: ['exchange', 'cex'] },
        { name: 'Analytics', url: '/next/analytics', keywords: ['charts', 'market', 'analysis'] },
        { name: 'Transactions', url: '/next/transactions', keywords: ['history', 'tx', 'transfer'] },
        { name: 'P&L', url: '/next/pnl', keywords: ['profit', 'loss', 'pnl'] },
        { name: 'Security', url: '/next/security', keywords: ['privacy', 'spam', 'approvals'] },
        { name: 'Wallets', url: '/next/wallets', keywords: ['wallet', 'address'] },
        { name: 'Settings', url: '/next/settings', keywords: ['config', 'api', 'keys'] },
    ];
    const q = query.toLowerCase();
    const pageResults = pageIndex.filter(p => p.name.toLowerCase().includes(q) || p.keywords.some(k => k.includes(q))).slice(0, 3);

    // Backend search — cancel any previous in-flight request
    if (_searchAbortController) _searchAbortController.abort();
    _searchAbortController = new AbortController();

    let tokens = [], walletResults = [], defiResults = [], stakingResults = [], exchangeResults = [];
    try {
        const resp = await v2Fetch(`${API_BASE}/search?q=${encodeURIComponent(query)}`, { signal: _searchAbortController.signal });
        if (resp.ok) {
            const data = await resp.json();
            tokens = data.tokens || [];
            walletResults = data.wallets || [];
            defiResults = data.defi || [];
            stakingResults = data.staking || [];
            exchangeResults = data.exchanges || [];
        }
    } catch (e) {
        if (e instanceof DOMException && e.name === 'AbortError') return; // silently ignore cancellations
        console.warn('[Search] Backend error:', e);
    }

    let html = '';

    function resultItem(href, name, sub) {
        return `<a class="v2-search-result-item" data-href="${escapeAttr(href)}" style="display:flex;align-items:center;justify-content:space-between;padding:10px 14px;text-decoration:none;color:var(--v2-text-primary);border-bottom:1px solid var(--v2-border);cursor:pointer;transition:background 0.15s;">
            <div>
                <div style="font-size:13px;font-weight:500;">${escapeHtml(name)}</div>
                <div style="font-size:11px;color:var(--v2-text-muted)">${escapeHtml(sub)}</div>
            </div>
            <span style="font-size:16px;color:var(--v2-text-muted)">&rsaquo;</span>
        </a>`;
    }

    function categoryLabel(text) {
        return `<div style="padding:8px 14px;font-size:10px;font-weight:600;text-transform:uppercase;color:var(--v2-text-muted);letter-spacing:0.05em;">${escapeHtml(text)}</div>`;
    }

    if (tokens.length > 0) {
        html += categoryLabel('Tokens');
        tokens.forEach(t => {
            const val = parseFloat(t.total_value_usd) > 0 ? formatCurrency(t.total_value_usd) : '';
            const sub = (t.blockchain || '') + (val ? ' \u00b7 ' + val : '');
            html += resultItem('/next/assets', t.ticker || t.name || '', sub);
        });
    }

    if (defiResults.length > 0) {
        html += categoryLabel('DeFi / Governance');
        defiResults.forEach(d => {
            const sub = (d.protocol || '') + (d.type ? ' \u00b7 ' + d.type : '');
            html += resultItem('/next/defi', d.token || d.name || '', sub);
        });
    }

    if (stakingResults.length > 0) {
        html += categoryLabel('Staking');
        stakingResults.forEach(s => {
            html += resultItem('/next/defi', s.token || s.name || '', s.protocol || '');
        });
    }

    if (exchangeResults.length > 0) {
        html += categoryLabel('Exchanges');
        exchangeResults.forEach(ex => {
            const val = parseFloat(ex.usd_value) > 0 ? formatCurrency(ex.usd_value) : '';
            html += resultItem('/next/exchanges', ex.currency || '', (ex.exchange || '') + (val ? ' \u00b7 ' + val : ''));
        });
    }

    if (walletResults.length > 0) {
        html += categoryLabel('Wallets');
        walletResults.forEach(w => {
            const addr = (w.address || '').length > 20 ? w.address.slice(0, 10) + '...' + w.address.slice(-8) : w.address;
            const displayLabel = w.label || w.ada_handle || addr;
            html += resultItem('/next/wallets', displayLabel, (w.blockchain || '') + ' \u00b7 ' + addr);
        });
    }

    if (pageResults.length > 0) {
        html += categoryLabel('Pages');
        pageResults.forEach(p => {
            html += resultItem(p.url, p.name, p.url);
        });
    }

    if (!html) {
        html = '<div style="padding:20px;text-align:center;color:var(--v2-text-muted);font-size:12px;">No results found</div>';
    }

    setSafeHTML(resultsEl, html);

    // Attach click handlers (DOMPurify strips onclick)
    resultsEl.querySelectorAll('.v2-search-result-item').forEach(el => {
        el.addEventListener('click', (e) => {
            e.preventDefault();
            const href = el.getAttribute('data-href');
            resultsEl.style.display = 'none';
            if (href && isSafeNavUrl(href)) window.location.href = href;
        });
        // Hover effect
        el.addEventListener('mouseenter', () => { el.style.background = 'var(--v2-bg-table-row-hover)'; });
        el.addEventListener('mouseleave', () => { el.style.background = 'transparent'; });
    });
}


// ============================================================================
// PORTFOLIO DONUT CHART
// ============================================================================

let _portfolioDonutChart = null;
let _donutSelectedIndex = -1;

const CHAIN_COLORS = {
    cardano: '#0033ad', bitcoin: '#f7931a', ethereum: '#627eea', solana: '#9945ff',
    polygon: '#8247e5', base: '#0052ff', algorand: '#00d2c2', bsc: '#f3ba2f',
    arbitrum: '#28a0f0', avalanche: '#e84142', tron: '#ff0013', xrp: '#23292f',
    dogecoin: '#c2a633', litecoin: '#345d9d', cosmos: '#2e3148', near: '#00c08b',
    ton: '#0098EA', polkadot: '#E6007A', stellar: '#14B6E7', fantom: '#1969FF',
};

function renderPortfolioDonut() {
    const canvas = document.getElementById('portfolioDonut');
    if (!canvas || typeof Chart === 'undefined' || !v2State.holdings.length) return;

    // Aggregate by blockchain (using inferBlockchain for holdings without blockchain field)
    const chainTotals = {};
    v2State.holdings.forEach(h => {
        const chain = inferBlockchain(h);
        const value = parseFloat(h.value_usd) || 0;
        if (value > 0) {
            // Merge exchange holdings into their chain if possible
            if (chain === 'exchange') {
                // Exchange assets: try to map by symbol to a chain
                const sym = (h.symbol || '').toUpperCase();
                const mappedChain = SYMBOL_TO_CHAIN[sym] || 'exchange';
                chainTotals[mappedChain] = (chainTotals[mappedChain] || 0) + value;
            } else {
                chainTotals[chain] = (chainTotals[chain] || 0) + value;
            }
        }
    });

    const entries = Object.entries(chainTotals).sort((a, b) => b[1] - a[1]);
    if (entries.length === 0) {
        // No holdings yet — likely still loading; show the chain loader
        const container = document.getElementById('donutContainer');
        if (container && !v2State.holdings.length) {
            let loader = document.getElementById('donutChainLoader');
            if (!loader) {
                loader = document.createElement('canvas');
                loader.id = 'donutChainLoader';
                loader.style.cssText = 'position:absolute;inset:0;';
                container.appendChild(loader);
            }
            loader.style.display = 'block';
            startChainLoader('donutChainLoader', { width: 240, height: 240, absolute: true });
        } else if (container) {
            setSafeHTML(container, '<div class="v2-empty" style="padding:32px"><div class="v2-empty-title">No allocation data</div></div>');
        }
        return;
    }
    stopChainLoader('donutChainLoader');

    const labels = entries.map(([chain]) => chain.charAt(0).toUpperCase() + chain.slice(1));
    const data = entries.map(([_, v]) => v);
    const colors = entries.map(([chain]) => CHAIN_COLORS[chain] || '#666');
    const total = data.reduce((s, v) => s + v, 0);

    // Set default center text
    const displayTotal = v2State.totalPortfolioValue > 0 ? v2State.totalPortfolioValue : total;
    const centerLabel = document.getElementById('donutCenterLabel');
    const centerValue = document.getElementById('donutCenterValue');
    const centerSub = document.getElementById('donutCenterSub');
    if (centerLabel) centerLabel.textContent = 'Portfolio Diversity';
    if (centerValue) centerValue.textContent = formatCurrency(displayTotal);
    if (centerSub) centerSub.textContent = '';

    if (_portfolioDonutChart) {
        // Update existing
        _portfolioDonutChart.data.labels = labels;
        _portfolioDonutChart.data.datasets[0].data = data;
        _portfolioDonutChart.data.datasets[0].backgroundColor = colors;
        _portfolioDonutChart.update('none');
        return;
    }

    _portfolioDonutChart = new Chart(canvas, {
        type: 'doughnut',
        data: {
            labels,
            datasets: [{ data, backgroundColor: colors, borderWidth: 0, borderRadius: 10, spacing: 4, hoverOffset: 6 }]
        },
        options: {
            responsive: true,
            maintainAspectRatio: true,
            cutout: '78%',
            plugins: {
                legend: { display: false },
                tooltip: {
                    callbacks: {
                        label: (ctx) => {
                            const val = ctx.raw || 0;
                            const pct = total > 0 ? ((val / displayTotal) * 100).toFixed(1) : '0';
                            return `${ctx.label}: ${formatCurrency(val)} (${pct}%)`;
                        },
                        title: () => ''
                    },
                    backgroundColor: 'rgba(0,0,0,0.85)',
                    bodyColor: '#fff',
                    bodyFont: { size: 12, weight: '600' },
                    padding: 10,
                    cornerRadius: 6,
                    displayColors: true,
                    boxWidth: 10,
                    boxHeight: 10,
                }
            },
            animation: { duration: 400, easing: 'easeOutQuart' },
            onClick: (evt, elements) => {
                if (!elements.length) {
                    _donutSelectedIndex = -1;
                    _resetDonutHighlight(entries, colors);
                    if (centerLabel) centerLabel.textContent = 'Total';
                    if (centerValue) centerValue.textContent = formatCurrency(displayTotal);
                    if (centerSub) centerSub.textContent = '';
                    return;
                }
                const idx = elements[0].index;
                if (_donutSelectedIndex === idx) {
                    _donutSelectedIndex = -1;
                    _resetDonutHighlight(entries, colors);
                    if (centerLabel) centerLabel.textContent = 'Total';
                    if (centerValue) centerValue.textContent = formatCurrency(displayTotal);
                    if (centerSub) centerSub.textContent = '';
                } else {
                    _donutSelectedIndex = idx;
                    _highlightDonutSegment(idx, entries, colors);
                    const [chain, val] = entries[idx];
                    const pct = displayTotal > 0 ? ((val / displayTotal) * 100).toFixed(1) + '%' : '';
                    if (centerLabel) centerLabel.textContent = chain.charAt(0).toUpperCase() + chain.slice(1);
                    if (centerValue) centerValue.textContent = formatCurrency(val);
                    if (centerSub) centerSub.textContent = pct;
                }
            },
            onHover: (evt, elements) => { canvas.style.cursor = elements.length ? 'pointer' : 'default'; }
        }
    });
}

function _highlightDonutSegment(activeIdx, entries, colors) {
    if (!_portfolioDonutChart) return;
    const ds = _portfolioDonutChart.data.datasets[0];
    ds.backgroundColor = colors.map((c, i) => i === activeIdx ? c : c + '40');
    ds.borderWidth = colors.map((_, i) => i === activeIdx ? 3 : 0);
    ds.borderColor = colors.map((_, i) => i === activeIdx ? '#ffffff' : 'transparent');
    _portfolioDonutChart.update('none');
}

function _resetDonutHighlight(entries, colors) {
    if (!_portfolioDonutChart) return;
    const ds = _portfolioDonutChart.data.datasets[0];
    ds.backgroundColor = colors;
    ds.borderWidth = 0;
    ds.borderColor = 'transparent';
    _portfolioDonutChart.update('none');
}


// ============================================================================
// TOP 3 HOLDINGS
// ============================================================================

function renderTopHoldings() {
    const container = document.getElementById('topHoldingsContainer');
    if (!container || !v2State.holdings.length) return;

    // Sort by value descending, take top 3
    const sorted = [...v2State.holdings]
        .filter(h => (parseFloat(h.value_usd) || 0) > 0)
        .sort((a, b) => (parseFloat(b.value_usd) || 0) - (parseFloat(a.value_usd) || 0))
        .slice(0, 5);

    if (!sorted.length) {
        setSafeHTML(container, '<div style="padding:20px;text-align:center;color:var(--v2-text-muted);font-size:12px;">No holdings data</div>');
        return;
    }

    const totalValue = v2State.totalPortfolioValue || sorted.reduce((s, h) => s + (parseFloat(h.value_usd) || 0), 0);

    let html = '';
    sorted.forEach((h, idx) => {
        const symbol = h.symbol || '???';
        const name = h.name || symbol;
        const value = parseFloat(h.value_usd) || 0;
        const amount = parseFloat(h.amount) || 0;
        const change = parseFloat(h.price_change_24h) || parseFloat(h.change_24h) || 0;
        const alloc = totalValue > 0 ? ((value / totalValue) * 100) : 0;
        const chain = (h.blockchain || '').toLowerCase();
        const changeClass = change >= 0 ? 'v2-value-positive' : 'v2-value-negative';
        const logoHtml = h.logo_url
            ? `<img src="${escapeAttr(h.logo_url)}" alt="" style="width:32px;height:32px;border-radius:50%;" onerror="this.style.display='none';this.nextElementSibling.style.display='flex'">`
            : '';
        const fallback = `<div style="width:32px;height:32px;border-radius:50%;background:${v2SymbolColor(symbol)};display:${h.logo_url ? 'none' : 'flex'};align-items:center;justify-content:center;font-size:12px;font-weight:600;color:#fff;">${escapeHtml(symbol.substring(0, 3))}</div>`;

        html += `<div style="display:flex;align-items:center;gap:12px;padding:8px 0;${idx < sorted.length - 1 ? 'border-bottom:1px solid var(--v2-border);' : ''}cursor:pointer;" data-symbol="${escapeAttr(symbol)}" data-chain="${escapeAttr(chain)}" class="top-holding-row">
            <div style="flex-shrink:0;">${logoHtml}${fallback}</div>
            <div style="flex:1;min-width:0;">
                <div style="display:flex;justify-content:space-between;align-items:baseline;">
                    <div style="font-size:14px;font-weight:600;color:var(--v2-text-heading);">${escapeHtml(name)}</div>
                    <div class="v2-blur" style="font-size:14px;font-weight:600;color:var(--v2-text-heading);">${formatCurrency(value)}</div>
                </div>
                <div style="display:flex;justify-content:space-between;align-items:center;margin-top:2px;">
                    <div style="font-size:11px;color:var(--v2-text-muted);">
                        <span class="v2-blur">${formatAmount(amount)} ${escapeHtml(symbol)}</span>
                        ${chain ? ' <span class="v2-chain-badge chain-' + escapeAttr(chain) + '" style="font-size:9px;padding:1px 6px;">' + escapeHtml(chain) + '</span>' : ''}
                    </div>
                    <div style="display:flex;align-items:center;gap:8px;">
                        <span class="${changeClass}" style="font-size:11px;font-weight:600;">${change >= 0 ? '+' : ''}${change.toFixed(2)}%</span>
                        <span style="font-size:10px;color:var(--v2-text-muted);">${alloc.toFixed(1)}%</span>
                    </div>
                </div>
            </div>
        </div>`;
    });

    setSafeHTML(container, html);

    // Attach click handlers
    container.querySelectorAll('.top-holding-row').forEach(row => {
        row.addEventListener('click', () => {
            openAssetDetail(row.dataset.symbol, row.dataset.chain || '');
        });
    });
}


// ============================================================================
// PORTFOLIO HEATMAP (TREEMAP) — Fix #7
// ============================================================================

function renderPortfolioHeatmap() {
    const container = document.getElementById('v2HeatmapContainer');
    const section = document.getElementById('heatmapSection');
    if (!container || !section) return;

    const holdings = v2State.holdings || [];
    // Only tokens with >$10 value
    const filtered = holdings.filter(h => (parseFloat(h.value_usd) || 0) >= 10);

    if (filtered.length < 2) {
        section.style.display = 'none';
        return;
    }

    section.style.display = '';

    // Build token list with 24h change
    const allTokens = [];
    for (const h of filtered) {
        const change24h = parseFloat(h.price_change_24h) || parseFloat(h.change_24h) || 0;
        allTokens.push({
            symbol: h.symbol || '???',
            value_usd: parseFloat(h.value_usd) || 0,
            change24h: change24h,
        });
    }
    allTokens.sort((a, b) => b.value_usd - a.value_usd);

    const containerWidth = container.clientWidth || 800;
    const totalHeight = Math.min(480, Math.max(280, allTokens.length * 20));

    // Layout as flat treemap
    const tiles = _layoutTreemapTiles(allTokens, containerWidth, totalHeight);

    let tilesHtml = '';
    // Prime the theme reads (first _getHeatmapColor call sets the globals)
    _getHeatmapColor(0);
    // Readable text on light themes: pick dark text when the neutral bg is light
    const [nr0, ng0, nb0] = (function() {
        const hex = (_lastHeatmapNeutral || '#1a1f2b').replace('#', '');
        return [parseInt(hex.slice(0, 2), 16), parseInt(hex.slice(2, 4), 16), parseInt(hex.slice(4, 6), 16)];
    })();
    const neutralLuma = 0.2126 * nr0 + 0.7152 * ng0 + 0.0722 * nb0;
    const textMain = neutralLuma > 140 ? '#111827' : '#fff';
    const textSoft = neutralLuma > 140 ? 'rgba(17,24,39,0.75)' : 'rgba(255,255,255,0.9)';
    const textFaint = neutralLuma > 140 ? 'rgba(17,24,39,0.55)' : 'rgba(255,255,255,0.7)';
    for (const tile of tiles) {
        const bgColor = _getHeatmapColor(tile.token.change24h);
        const changeStr = (tile.token.change24h >= 0 ? '+' : '') + tile.token.change24h.toFixed(2) + '%';
        const valueStr = formatCurrency(tile.token.value_usd);

        // Size text based on tile area
        const area = tile.w * tile.h;
        let symbolSize, changeSize, valueSize;
        if (area > 40000) {
            symbolSize = '1.6rem'; changeSize = '1.1rem'; valueSize = '0.9rem';
        } else if (area > 20000) {
            symbolSize = '1.3rem'; changeSize = '0.95rem'; valueSize = '0.8rem';
        } else if (area > 8000) {
            symbolSize = '1rem'; changeSize = '0.8rem'; valueSize = '0.7rem';
        } else if (area > 3000) {
            symbolSize = '0.85rem'; changeSize = '0.7rem'; valueSize = '0.6rem';
        } else if (area > 1000) {
            symbolSize = '0.7rem'; changeSize = '0.55rem'; valueSize = '0';
        } else {
            symbolSize = '0.6rem'; changeSize = '0'; valueSize = '0';
        }

        tilesHtml += '<div style="' +
            'position:absolute;left:' + tile.x + 'px;top:' + tile.y + 'px;' +
            'width:' + tile.w + 'px;height:' + tile.h + 'px;' +
            'background:' + bgColor + ';border-radius:3px;' +
            'display:flex;flex-direction:column;align-items:center;justify-content:center;' +
            'overflow:hidden;cursor:default;transition:filter 0.15s;' +
            'border:1px solid rgba(0,0,0,0.15);" ' +
            'title="' + escapeAttr(tile.token.symbol + ': ' + valueStr + ' (' + changeStr + ')') + '">' +
            '<span style="font-size:' + symbolSize + ';font-weight:700;color:' + textMain + ';text-shadow:0 1px 2px rgba(0,0,0,0.25);">' + escapeHtml(tile.token.symbol) + '</span>' +
            (changeSize !== '0' ? '<span style="font-size:' + changeSize + ';font-weight:600;color:' + textSoft + ';">' + changeStr + '</span>' : '') +
            (valueSize !== '0' ? '<span style="font-size:' + valueSize + ';color:' + textFaint + ';" class="v2-blur">' + valueStr + '</span>' : '') +
            '</div>';
    }

    setSafeHTML(container, '<div style="position:relative;width:' + containerWidth + 'px;height:' + totalHeight + 'px;">' + tilesHtml + '</div>');
}

function _getHeatmapColor(change) {
    // Theme-aware gradient: accent (gain) / red (loss) over the theme's card
    // background — the old hardcoded #1a1f2b neutral read as off-palette blue
    // on every fx theme.
    const style = getComputedStyle(document.documentElement);
    const successHex = style.getPropertyValue('--v2-accent').trim() || '#00d26a';
    const errorHex = style.getPropertyValue('--v2-red').trim() || '#ff5252';
    const bgHex = style.getPropertyValue('--v2-bg-card').trim() || '#1a1f2b';

    function hexToRgb(hex) {
        hex = hex.replace('#', '');
        if (hex.length === 3) hex = hex[0]+hex[0]+hex[1]+hex[1]+hex[2]+hex[2];
        return [parseInt(hex.slice(0, 2), 16), parseInt(hex.slice(2, 4), 16), parseInt(hex.slice(4, 6), 16)];
    }
    // Expose the tile bg so the renderer can pick readable text colors
    _lastHeatmapNeutral = bgHex;
    _lastHeatmapAccent = successHex;
    function lerp(a, b, t) { return Math.round(a + (b - a) * t); }

    const [sr, sg, sb] = hexToRgb(successHex);
    const [er, eg, eb] = hexToRgb(errorHex);
    const [nr, ng, nb] = hexToRgb(bgHex);

    const clamped = Math.max(-15, Math.min(15, change));
    const intensity = Math.abs(clamped) / 15;

    if (clamped >= 0) {
        return 'rgb(' + lerp(nr, sr, intensity) + ', ' + lerp(ng, sg, intensity) + ', ' + lerp(nb, sb, intensity) + ')';
    } else {
        return 'rgb(' + lerp(nr, er, intensity) + ', ' + lerp(ng, eg, intensity) + ', ' + lerp(nb, eb, intensity) + ')';
    }
}

// Squarified treemap layout
function _layoutTreemapTiles(tokens, width, height) {
    if (tokens.length === 0) return [];
    const totalValue = tokens.reduce((s, t) => s + t.value_usd, 0);
    if (totalValue === 0) return [];

    const results = [];
    const remaining = tokens.map(t => ({ token: t, area: (t.value_usd / totalValue) * width * height }));
    _squarify(remaining, [], { x: 0, y: 0, w: width, h: height }, results);
    return results;
}

function _squarify(items, row, rect, results) {
    if (items.length === 0) { _layoutRow(row, rect, results); return; }
    if (row.length === 0) { row.push(items[0]); _squarify(items.slice(1), row, rect, results); return; }
    const rowWithNext = [...row, items[0]];
    if (_worstRatio(row, rect) >= _worstRatio(rowWithNext, rect)) {
        _squarify(items.slice(1), rowWithNext, rect, results);
    } else {
        const newRect = _layoutRow(row, rect, results);
        _squarify(items, [], newRect, results);
    }
}

function _worstRatio(row, rect) {
    const totalArea = row.reduce((s, r) => s + r.area, 0);
    const shortSide = Math.min(rect.w, rect.h);
    if (shortSide === 0 || totalArea === 0) return Infinity;
    let worst = 0;
    for (const item of row) {
        const ratio = Math.max(
            (shortSide * shortSide * item.area) / (totalArea * totalArea),
            (totalArea * totalArea) / (shortSide * shortSide * item.area)
        );
        worst = Math.max(worst, ratio);
    }
    return worst;
}

function _layoutRow(row, rect, results) {
    if (row.length === 0) return rect;
    const totalArea = row.reduce((s, r) => s + r.area, 0);
    const horizontal = rect.w >= rect.h;
    if (horizontal) {
        const rowWidth = totalArea / rect.h;
        let y = rect.y;
        for (const item of row) {
            const h = item.area / rowWidth;
            results.push({ token: item.token, x: Math.round(rect.x), y: Math.round(y), w: Math.max(1, Math.round(rowWidth) - 1), h: Math.max(1, Math.round(h) - 1) });
            y += h;
        }
        return { x: rect.x + rowWidth, y: rect.y, w: rect.w - rowWidth, h: rect.h };
    } else {
        const rowHeight = totalArea / rect.w;
        let x = rect.x;
        for (const item of row) {
            const w = item.area / rowHeight;
            results.push({ token: item.token, x: Math.round(x), y: Math.round(rect.y), w: Math.max(1, Math.round(w) - 1), h: Math.max(1, Math.round(rowHeight) - 1) });
            x += w;
        }
        return { x: rect.x, y: rect.y + rowHeight, w: rect.w, h: rect.h - rowHeight };
    }
}


// ============================================================================
// BALANCE HISTORY COLLECTION
// ============================================================================

let _collectPolling = null;
let _collectPollInterval = 3000;  // start at 3s, doubles with no progress, caps at 30s
let _collectLastStatus = null;

function initCollectHistory() {
    const btn = document.getElementById('collectHistoryBtn');
    if (!btn) return;

    btn.addEventListener('click', startCollectHistory);

    // Check if there's an active collection
    checkCollectStatus();
}

async function startCollectHistory() {
    const btn = document.getElementById('collectHistoryBtn');
    const statusEl = document.getElementById('collectStatus');
    if (!btn) return;

    btn.disabled = true;
    btn.classList.add('syncing');
    if (statusEl) {
        statusEl.style.display = 'inline';
        statusEl.textContent = 'Starting collection...';
    }
    showToast('Starting balance history collection...', 'success');

    try {
        const resp = await v2Fetch(`${API_BASE}/balance-history/collect`, { method: 'POST' });
        if (resp.ok) {
            const data = await resp.json();
            if (data.status === 'started' || data.status === 'completed') {
                // Start polling for progress with exponential backoff
                _collectPollInterval = 3000;
                _collectLastStatus = null;
                _collectPolling = setTimeout(checkCollectStatus, _collectPollInterval);
            }
        } else {
            showToast('Failed to start collection', 'error');
            btn.disabled = false;
            btn.classList.remove('syncing');
            if (statusEl) statusEl.style.display = 'none';
        }
    } catch (e) {
        showToast('Collection error', 'error');
        btn.disabled = false;
        btn.classList.remove('syncing');
        if (statusEl) statusEl.style.display = 'none';
    }
}

async function checkCollectStatus() {
    const btn = document.getElementById('collectHistoryBtn');
    const statusEl = document.getElementById('collectStatus');

    try {
        const resp = await v2Fetch(`${API_BASE}/balance-history/collect/status`);
        if (!resp.ok) return;
        const data = await resp.json();

        if (data.status === 'running' || data.status === 'planning') {
            if (btn) { btn.disabled = true; btn.classList.add('syncing'); }
            if (statusEl) {
                statusEl.style.display = 'inline';
                const pct = parseFloat(data.progress) || 0;
                statusEl.textContent = `${data.step || 'Processing...'} ${pct > 0 ? '(' + pct.toFixed(0) + '%)' : ''}`;
            }
            // Exponential backoff: double interval when status unchanged, reset when it changes, cap at 30s
            if (data.status === _collectLastStatus) {
                _collectPollInterval = Math.min(_collectPollInterval * 2, 30000);
            } else {
                _collectPollInterval = 3000;
            }
            _collectLastStatus = data.status;
            _collectPolling = setTimeout(checkCollectStatus, _collectPollInterval);
        } else {
            // Completed, failed, or idle
            if (_collectPolling) {
                clearTimeout(_collectPolling);
                _collectPolling = null;
            }
            if (btn) { btn.disabled = false; btn.classList.remove('syncing'); }
            if (statusEl) {
                if (data.status === 'completed') {
                    statusEl.textContent = 'Collection complete!';
                    showToast('Balance history collection complete', 'success');
                    // Reload chart with fresh data
                    loadChart(v2State.currentChartRange);
                    setTimeout(() => { statusEl.style.display = 'none'; }, 5000);
                } else if (data.status === 'failed') {
                    statusEl.textContent = 'Collection failed';
                    showToast('Collection failed: ' + (data.error_message || 'Unknown error'), 'error');
                    setTimeout(() => { statusEl.style.display = 'none'; }, 5000);
                } else {
                    statusEl.style.display = 'none';
                }
            }
        }
    } catch (e) {
        // Silently ignore status check errors
    }
}


// ============================================================================
// NAVIGATION HELPER
// ============================================================================

function navigateTo(page) {
    const routes = {
        'dashboard': '/next/',
        'assets': '/next/assets',
        'nfts': '/next/nfts',
        'defi': '/next/defi',
        'exchanges': '/next/exchanges',
        'analytics': '/next/analytics',
        'transactions': '/next/transactions',
        'pnl': '/next/pnl',
        'security': '/next/security',
        'wallets': '/next/wallets',
        'settings': '/next/settings',
        'help': '/next/help',
    };
    const url = routes[page] || '/next/';
    window.location.href = url;
}


// ============================================================================
// TOAST NOTIFICATIONS
// ============================================================================

function showToast(message, type = 'success', opts = {}) {
    const container = document.getElementById('toastContainer');
    if (!container) return;

    const toast = document.createElement('div');
    toast.className = `v2-toast ${type}`;
    if (opts.loader) {
        // Work-in-progress toast: mini blockchain-propagation graphic + text
        toast.style.display = 'flex';
        toast.style.alignItems = 'center';
        toast.style.gap = '10px';
        const mini = document.createElement('canvas');
        mini.className = 'v2-toast-chain';
        mini.width = 72; mini.height = 20;
        mini.style.cssText = 'width:72px;height:20px;flex:0 0 auto;';
        const label = document.createElement('span');
        label.textContent = message;
        toast.appendChild(mini);
        toast.appendChild(label);
        container.appendChild(toast);
        startChainLoader(mini.id = 'toastChain_' + Date.now(), { width: 72, height: 20 });
    } else {
        toast.textContent = message;
        container.appendChild(toast);
    }

    setTimeout(() => {
        if (opts.loader && toast.querySelector('canvas')) {
            stopChainLoader(toast.querySelector('canvas').id);
        }
        toast.style.opacity = '0';
        toast.style.transform = 'translateX(20px)';
        setTimeout(() => toast.remove(), 300);
    }, 3000);
}


// ============================================================================
// LOGOUT
// ============================================================================

async function logout() {
    const token = localStorage.getItem('abct_token');
    try {
        const headers = { 'Content-Type': 'application/json' };
        if (token) headers['Authorization'] = `Bearer ${token}`;
        await fetch('/auth/logout', {
            method: 'POST',
            credentials: 'same-origin',
            headers
        });
    } catch (e) { /* best-effort server revocation */ }
    localStorage.removeItem('abct_token');
    localStorage.removeItem('abct_username');
    localStorage.removeItem('is_demo');
    if (window.location.pathname.indexOf('/next') === 0) {
        window.location.href = '/next/login?logout=1';
    } else {
        window.location.href = '/login.html?logout=1';
    }
}


// ============================================================================
// FORMATTERS
// ============================================================================

// Local time-zone abbreviation for a Date, e.g. "CDT"/"CST" (mirrors
// formatRefreshTimestamp in /static/js/app.js for the classic pages).
function localTzAbbr(date) {
    const d = date || new Date();
    try {
        const parts = new Intl.DateTimeFormat('en-US', { timeZoneName: 'short' }).formatToParts(d);
        const tzn = parts.find(p => p.type === 'timeZoneName');
        if (tzn && tzn.value) return tzn.value;
    } catch (e) { /* fall through to offset form */ }
    const off = -d.getTimezoneOffset();
    const sign = off >= 0 ? '+' : '-';
    const abs = Math.abs(off);
    return `GMT${sign}${Math.floor(abs / 60)}${abs % 60 ? ':' + String(abs % 60).padStart(2, '0') : ''}`;
}

// Shared "last refreshed" stamp: MM/DD H:MM AM/PM TZ (e.g. "10/18 4:32 PM CDT"),
// device-local time — same contract as the classic app's helper.
function formatRefreshTimestamp(date) {
    const d = date instanceof Date && !isNaN(date) ? date : new Date();
    const mm = String(d.getMonth() + 1).padStart(2, '0');
    const dd = String(d.getDate()).padStart(2, '0');
    const time = d.toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit', hour12: true });
    return `${mm}/${dd} ${time} ${localTzAbbr(d)}`;
}

// Parse a server timestamp: some endpoints return naive UTC (no "Z" suffix),
// which `new Date()` would otherwise misread as local time.
function parseServerDate(ts) {
    if (ts instanceof Date) return ts;
    if (typeof ts !== 'string') return new Date(ts);
    if (!ts.endsWith('Z') && !ts.includes('+')) {
        ts = ts.replace(' ', 'T') + 'Z';
    }
    return new Date(ts);
}

function formatCurrency(value) {
    if (value === null || value === undefined) return '$0.00';
    const num = typeof value === 'number' ? value : parseFloat(value);
    if (isNaN(num)) return '$0.00';
    return new Intl.NumberFormat('en-US', {
        style: 'currency',
        currency: 'USD',
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
    }).format(num);
}

function formatPrice(value) {
    if (value === null || value === undefined) return '$0.00';
    const num = typeof value === 'number' ? value : parseFloat(value);
    if (isNaN(num) || num === 0) return '$0.00';
    if (num < 0.01) return '$' + num.toFixed(6);
    if (num < 1) return '$' + num.toFixed(4);
    return formatCurrency(num);
}

function formatAmount(value) {
    // Ensure numeric — API may return strings, objects, or null
    if (value === null || value === undefined) return '0';
    const num = typeof value === 'number' ? value : parseFloat(value);
    if (isNaN(num) || num === 0) return '0';
    if (num >= 1e9) return (num / 1e9).toFixed(2) + 'B';
    if (num >= 1e6) return (num / 1e6).toFixed(2) + 'M';
    if (num >= 1e4) return num.toLocaleString('en-US', { maximumFractionDigits: 0 });
    if (num >= 1) return num.toLocaleString('en-US', { maximumFractionDigits: 2 });
    return num.toFixed(6);
}

function formatCompact(value) {
    if (value === null || value === undefined) return '$0';
    const num = typeof value === 'number' ? value : parseFloat(value);
    if (isNaN(num) || num === 0) return '$0';
    if (num >= 1e12) return '$' + (num / 1e12).toFixed(1) + 'T';
    if (num >= 1e9) return '$' + (num / 1e9).toFixed(1) + 'B';
    if (num >= 1e6) return '$' + (num / 1e6).toFixed(1) + 'M';
    if (num >= 1e3) return '$' + (num / 1e3).toFixed(1) + 'K';
    return formatCurrency(num);
}


// ============================================================================
// SAFETY UTILITIES
// ============================================================================

function setSafeHTML(element, html) {
    if (!element) return;
    if (typeof DOMPurify !== 'undefined') {
        // All V2 HTML is developer-authored with user data escaped via escapeHtml/escapeAttr.
        // DOMPurify is belt-and-suspenders protection.
        const purifyConfig = {
            ADD_ATTR: ['onclick', 'onchange', 'onerror'],
            ADD_TAGS: ['canvas'],
        };

        // Table elements (<tr>, <td>, <th>) are invalid outside a <table> context.
        // DOMPurify parses HTML using the browser's parser, which strips orphaned
        // table elements in a <div>/<body> context. To preserve them, we wrap in a
        // <table> for sanitization, then extract the sanitized content.
        const tagName = element.tagName ? element.tagName.toLowerCase() : '';
        const isTableContext = ['tbody', 'thead', 'tfoot', 'table', 'tr'].includes(tagName);

        if (isTableContext && /<\s*t[rdh]/i.test(html)) {
            // Wrap in table context so the browser parser preserves <tr>/<td>/<th>
            const wrapper = tagName === 'tr' ? '<table><tbody><tr>' : '<table><tbody>';
            const wrapperEnd = tagName === 'tr' ? '</tr></tbody></table>' : '</tbody></table>';
            const wrapped = wrapper + html + wrapperEnd;
            const sanitized = DOMPurify.sanitize(wrapped, {
                ...purifyConfig,
                WHOLE_DOCUMENT: false,
                RETURN_DOM: true,
            });
            // Extract the content from the wrapper — get the matching inner element
            const inner = tagName === 'tr'
                ? sanitized.querySelector('tr')
                : sanitized.querySelector('tbody');
            if (inner) {
                element.innerHTML = inner.innerHTML; // setSafeHTML internals — already sanitized via RETURN_DOM
            } else {
                // Fallback: set directly (content is developer-authored) — setSafeHTML path
                element.innerHTML = html; // setSafeHTML internals — sanitized above
            }
        } else {
            element.innerHTML = DOMPurify.sanitize(html, purifyConfig);
        }
    } else {
        // DOMPurify not yet loaded — setSafeHTML fallback for developer-authored HTML
        element.innerHTML = html; // setSafeHTML internals — all V2 HTML is developer-authored
    }
}

function escapeHtml(text) {
    if (!text) return '';
    const div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
}

// Navigation target guard (CodeQL js/xss-through-dom): only same-origin http(s)
// URLs or relative paths; blocks javascript:, data:, and protocol-relative //host.
function isSafeNavUrl(url) {
    if (typeof url !== 'string') return false;
    const t = url.trim();
    if (!t || /^[\\/]{2}/.test(t) || /^\/\\/.test(t)) return false;
    try {
        const u = new URL(t, window.location.href);
        return (u.protocol === 'http:' || u.protocol === 'https:') && u.origin === window.location.origin;
    } catch (e) {
        return false;
    }
}

function escapeAttr(text) {
    if (!text) return '';
    return text.replace(/"/g, '&quot;').replace(/'/g, '&#39;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

function setText(id, text) {
    const el = document.getElementById(id);
    if (el) {
        el.textContent = text;
        // Remove any skeleton children
        const skeletons = el.querySelectorAll('.v2-skeleton');
        skeletons.forEach(s => s.remove());
    }
}


// ============================================================================
// BLOCKCHAIN BREAKDOWN MODAL (Priority 2 Feature 3)
// ============================================================================
// Opens when clicking a chain badge/name in the portfolio or elsewhere.
// Shows: DeFiLlama metrics (mcap, TVL, stables, volume), your holdings on that chain,
// supply metrics, donut breakdown.

let _chainBreakdownChart = null;

function initChainBreakdownModal() {
    // Create the modal if it doesn't exist
    if (document.getElementById('chainBreakdownModal')) return;

    const modalHtml = `
        <div class="v2-modal-overlay" id="chainBreakdownModal" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,0.65);z-index:500;display:none;justify-content:center;align-items:center;">
            <div style="background:var(--v2-bg-modal);border:1px solid var(--v2-border);border-radius:var(--v2-radius-xl);width:90%;max-width:640px;max-height:90vh;overflow-y:auto;box-shadow:var(--v2-shadow-lg);position:relative;">
                <button id="chainBreakdownClose" style="position:absolute;top:12px;right:12px;background:rgba(255,255,255,0.1);border:none;color:var(--v2-text-primary);width:32px;height:32px;border-radius:50%;cursor:pointer;font-size:18px;display:flex;align-items:center;justify-content:center;z-index:10;">&times;</button>
                <div style="padding:24px;">
                    <h3 style="font-size:18px;font-weight:700;color:var(--v2-text-heading);margin:0 0 16px;" id="cbdChainName">Chain Breakdown</h3>

                    <!-- DeFiLlama metrics -->
                    <div style="display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-bottom:20px;" id="cbdMetrics">
                        <div style="background:var(--v2-bg-input);border-radius:var(--v2-radius-sm);padding:10px;text-align:center;">
                            <div style="font-size:10px;color:var(--v2-text-muted);text-transform:uppercase;">Market Cap</div>
                            <div style="font-size:14px;font-weight:600;color:var(--v2-text-heading);" id="cbdMcap">--</div>
                        </div>
                        <div style="background:var(--v2-bg-input);border-radius:var(--v2-radius-sm);padding:10px;text-align:center;">
                            <div style="font-size:10px;color:var(--v2-text-muted);text-transform:uppercase;">TVL</div>
                            <div style="font-size:14px;font-weight:600;color:var(--v2-text-heading);" id="cbdTvl">--</div>
                        </div>
                        <div style="background:var(--v2-bg-input);border-radius:var(--v2-radius-sm);padding:10px;text-align:center;">
                            <div style="font-size:10px;color:var(--v2-text-muted);text-transform:uppercase;">Stablecoins</div>
                            <div style="font-size:14px;font-weight:600;color:var(--v2-text-heading);" id="cbdStables">--</div>
                        </div>
                        <div style="background:var(--v2-bg-input);border-radius:var(--v2-radius-sm);padding:10px;text-align:center;">
                            <div style="font-size:10px;color:var(--v2-text-muted);text-transform:uppercase;">24h Volume</div>
                            <div style="font-size:14px;font-weight:600;color:var(--v2-text-heading);" id="cbdVolume">--</div>
                        </div>
                    </div>

                    <!-- Holdings summary -->
                    <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:20px;">
                        <div style="background:var(--v2-bg-input);border-radius:var(--v2-radius-sm);padding:12px;">
                            <div style="font-size:11px;color:var(--v2-text-muted);">Your Holdings</div>
                            <div style="font-size:18px;font-weight:700;color:var(--v2-text-heading);" id="cbdHoldings">--</div>
                        </div>
                        <div style="background:var(--v2-bg-input);border-radius:var(--v2-radius-sm);padding:12px;">
                            <div style="font-size:11px;color:var(--v2-text-muted);">Asset Types</div>
                            <div style="font-size:18px;font-weight:700;color:var(--v2-text-heading);" id="cbdAssetCount">--</div>
                        </div>
                    </div>

                    <!-- Donut chart -->
                    <div style="display:flex;gap:20px;align-items:center;min-height:200px;" id="cbdChartArea">
                        <div style="flex:1;max-width:240px;"><canvas id="cbdDonut" width="240" height="240"></canvas></div>
                        <div style="flex:1;font-size:12px;" id="cbdLegend"></div>
                    </div>
                </div>
            </div>
        </div>
    `;

    const div = document.createElement('div');
    setSafeHTML(div, modalHtml);
    document.body.appendChild(div.firstElementChild);

    // Close handlers
    document.getElementById('chainBreakdownClose').addEventListener('click', closeChainBreakdown);
    document.getElementById('chainBreakdownModal').addEventListener('click', (e) => {
        if (e.target.id === 'chainBreakdownModal') closeChainBreakdown();
    });
}

async function openChainBreakdown(blockchain) {
    initChainBreakdownModal();
    const modal = document.getElementById('chainBreakdownModal');
    modal.style.display = 'flex';

    const chainName = blockchain.charAt(0).toUpperCase() + blockchain.slice(1);
    setText('cbdChainName', chainName + ' Breakdown');

    // Reset
    ['cbdMcap', 'cbdTvl', 'cbdStables', 'cbdVolume', 'cbdHoldings', 'cbdAssetCount'].forEach(id => setText(id, '...'));
    setSafeHTML(document.getElementById('cbdLegend'), '');

    // Fetch chain breakdown metrics from backend
    try {
        const resp = await v2Fetch('/analytics/chain-breakdown/' + encodeURIComponent(blockchain));
        if (resp.ok) {
            const data = await resp.json();
            if (data.success) {
                setText('cbdTvl', data.tvl ? formatCompact(parseFloat(data.tvl)) : 'N/A');
                setText('cbdStables', data.stablecoin_supply > 0 ? formatCompact(parseFloat(data.stablecoin_supply)) : 'N/A');
                setText('cbdVolume', data.dex_volume_24h ? formatCompact(parseFloat(data.dex_volume_24h)) : 'N/A');
            }
        }
    } catch(e) { console.error('Chain breakdown error:', e); }

    // Fetch market cap from prices
    const chainSymbolMap = { 'cardano': 'ADA', 'ethereum': 'ETH', 'bitcoin': 'BTC', 'solana': 'SOL', 'polygon': 'MATIC', 'base': 'ETH' };
    const priceSymbol = chainSymbolMap[blockchain];
    try {
        const priceResp = await v2Fetch('/prices/all');
        if (priceResp.ok) {
            const priceData = await priceResp.json();
            const prices = priceData.prices || priceData || {};
            const p = prices[priceSymbol] || {};
            if (typeof p === 'object' && p.market_cap) {
                setText('cbdMcap', formatCompact(parseFloat(p.market_cap)));
            } else {
                setText('cbdMcap', 'N/A');
            }
        }
    } catch(e) { setText('cbdMcap', 'N/A'); }

    // Fetch holdings for this chain from all-holdings
    try {
        const resp = await v2Fetch('/portfolio/all-holdings');
        if (resp.ok) {
            const data = await resp.json();
            const holdings = (data.holdings || []).filter(h => {
                const hChain = (h.chain || h.blockchain || h.source || '').toLowerCase();
                return hChain === blockchain || (blockchain === 'base' && hChain === 'base');
            });

            const totalValue = holdings.reduce((s, h) => s + (parseFloat(h.value_usd) || 0), 0);
            setText('cbdHoldings', formatCurrency(totalValue));
            setText('cbdAssetCount', holdings.length.toString());

            // Render donut chart
            renderChainDonut(holdings, blockchain);
        }
    } catch(e) {
        console.error('Holdings fetch error:', e);
        setText('cbdHoldings', 'N/A');
    }
}

function renderChainDonut(holdings, blockchain) {
    const canvas = document.getElementById('cbdDonut');
    if (!canvas) return;

    if (_chainBreakdownChart) {
        _chainBreakdownChart.destroy();
        _chainBreakdownChart = null;
    }

    const filtered = holdings.filter(h => (parseFloat(h.value_usd) || 0) > 0).sort((a, b) => (parseFloat(b.value_usd) || 0) - (parseFloat(a.value_usd) || 0));
    if (!filtered.length) {
        setSafeHTML(document.getElementById('cbdChartArea'), '<div style="text-align:center;padding:40px;color:var(--v2-text-muted);">No holdings on this chain</div>');
        return;
    }

    // Top 8 + others
    const top = filtered.slice(0, 8);
    const otherValue = filtered.slice(8).reduce((s, h) => s + (parseFloat(h.value_usd) || 0), 0);

    const labels = top.map(h => h.symbol || h.name || 'Unknown');
    const values = top.map(h => parseFloat(h.value_usd) || 0);
    if (otherValue > 0) {
        labels.push('Other');
        values.push(otherValue);
    }

    const colors = ['#0033ad', '#627eea', '#f7931a', '#14f195', '#8247e5', '#e84142', '#2775ca', '#00d4ff', '#666'];

    _chainBreakdownChart = new Chart(canvas.getContext('2d'), {
        type: 'doughnut',
        data: {
            labels,
            datasets: [{ data: values, backgroundColor: colors.slice(0, labels.length), borderWidth: 0 }]
        },
        options: {
            responsive: true,
            maintainAspectRatio: true,
            cutout: '60%',
            plugins: {
                legend: { display: false },
                tooltip: {
                    callbacks: { label: (ctx) => ctx.label + ': ' + formatCurrency(ctx.raw) }
                }
            }
        }
    });

    // Render legend
    const totalValue = values.reduce((s, v) => s + v, 0);
    let legendHtml = '';
    labels.forEach((label, i) => {
        const pct = totalValue > 0 ? ((values[i] / totalValue) * 100).toFixed(1) : 0;
        legendHtml += '<div style="display:flex;align-items:center;gap:8px;padding:3px 0;">' +
            '<span style="width:10px;height:10px;border-radius:50%;background:' + colors[i] + ';flex-shrink:0;"></span>' +
            '<span style="color:var(--v2-text-primary);flex:1;">' + escapeHtml(label) + '</span>' +
            '<span class="v2-blur" style="color:var(--v2-text-secondary);">' + formatCurrency(values[i]) + '</span>' +
            '<span style="color:var(--v2-text-muted);min-width:40px;text-align:right;">' + pct + '%</span>' +
            '</div>';
    });
    setSafeHTML(document.getElementById('cbdLegend'), legendHtml);
}

function closeChainBreakdown() {
    const modal = document.getElementById('chainBreakdownModal');
    if (modal) modal.style.display = 'none';
    if (_chainBreakdownChart) {
        _chainBreakdownChart.destroy();
        _chainBreakdownChart = null;
    }
}


// ============================================================================
// "BY CHAIN" CHART TOGGLE
// ============================================================================

let _byChainMode = false;
let _byChainChartInstance = null;

function initByChainToggle() {
    const chartHeader = document.querySelector('.v2-chart-header');
    if (!chartHeader) return;

    // Insert toggle button after the range buttons
    const rangesDiv = document.getElementById('chartRanges');
    if (!rangesDiv) return;

    const toggleBtn = document.createElement('button');
    toggleBtn.className = 'v2-range-btn';
    toggleBtn.id = 'byChainToggle';
    toggleBtn.title = 'Toggle between total and by-chain view';
    toggleBtn.textContent = 'By Chain';
    toggleBtn.style.marginLeft = '8px';
    toggleBtn.addEventListener('click', toggleByChainMode);
    rangesDiv.appendChild(toggleBtn);
}

function toggleByChainMode() {
    _byChainMode = !_byChainMode;
    const btn = document.getElementById('byChainToggle');
    if (btn) btn.classList.toggle('active', _byChainMode);

    if (_byChainMode) {
        loadByChainChart(v2State.currentChartRange);
    } else {
        // Restore normal chart
        if (_byChainChartInstance) {
            _byChainChartInstance.destroy();
            _byChainChartInstance = null;
        }
        if (v2State.chartData) {
            renderChart(v2State.chartData);
        }
    }
}

async function loadByChainChart(range) {
    try {
        const resp = await v2Fetch(API_BASE + '/portfolio/chart/unified?by_chain=true&range=' + encodeURIComponent(range));
        if (!resp.ok) return;
        const result = await resp.json();
        if (!result.data || result.data.length < 2) return;
        renderByChainChart(result);
    } catch(e) {
        console.error('By-chain chart error:', e);
    }
}

function renderByChainChart(result) {
    const canvas = document.getElementById('portfolioChart');
    if (!canvas) return;

    // Destroy existing charts
    if (v2State.chartInstance) {
        v2State.chartInstance.destroy();
        v2State.chartInstance = null;
    }
    if (_byChainChartInstance) {
        _byChainChartInstance.destroy();
        _byChainChartInstance = null;
    }

    const skeleton = document.getElementById('chartSkeleton');
    if (skeleton) skeleton.style.display = 'none';
    stopChainLoader('chartChainLoader');

    const data = result.data;
    const chainSet = new Set();
    data.forEach(function(d) {
        if (d.chains) Object.keys(d.chains).forEach(function(k) { chainSet.add(k); });
    });
    const chains = Array.from(chainSet);

    const chainColors = {
        'cardano': '#0033ad', 'bitcoin': '#f7931a', 'ethereum': '#627eea',
        'solana': '#14f195', 'polygon': '#8247e5', 'base': '#0052ff',
        'algorand': '#00d2c2', 'bsc': '#f3ba2f', 'arbitrum': '#28a0f0',
        'avalanche': '#e84142',
    };

    const labels = data.map(function(d) {
        try { return new Date(d.date).toLocaleDateString('en-US', { month: 'short', day: 'numeric' }); }
        catch(e) { return ''; }
    });

    const chainAvgs = chains.map(function(chain) {
        const avg = data.reduce(function(s, d) { return s + (parseFloat(d.chains && d.chains[chain]) || 0); }, 0) / data.length;
        return { chain: chain, avg: avg };
    }).sort(function(a, b) { return b.avg - a.avg; });

    const datasets = chainAvgs.map(function(item) {
        const color = chainColors[item.chain] || '#888';
        return {
            label: item.chain.charAt(0).toUpperCase() + item.chain.slice(1),
            data: data.map(function(d) { return parseFloat(d.chains && d.chains[item.chain]) || 0; }),
            backgroundColor: color + '40',
            borderColor: color,
            borderWidth: 1.5,
            fill: true,
            pointRadius: 0,
            tension: 0.3,
        };
    });

    const style = getComputedStyle(document.documentElement);
    const gridColor = style.getPropertyValue('--v2-chart-grid').trim() || 'rgba(255,255,255,0.04)';
    const textColor = style.getPropertyValue('--v2-chart-text').trim() || '#5a6475';

    _byChainChartInstance = new Chart(canvas.getContext('2d'), {
        type: 'line',
        data: { labels: labels, datasets: datasets },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            interaction: { mode: 'index', intersect: false },
            plugins: {
                legend: { labels: { color: textColor, font: { size: 10 }, usePointStyle: true, pointStyleWidth: 8, padding: 8 } },
                tooltip: {
                    mode: 'index', intersect: false,
                    callbacks: {
                        label: function(ctx) { return ctx.dataset.label + ': ' + formatCurrency(ctx.parsed.y); },
                        footer: function(items) {
                            var total = items.reduce(function(s, i) { return s + (parseFloat(i.parsed.y) || 0); }, 0);
                            return 'Total: ' + formatCurrency(total);
                        }
                    }
                }
            },
            scales: {
                x: { grid: { color: gridColor }, ticks: { color: textColor, font: { size: 10 }, maxTicksLimit: 8 }, border: { display: false }, stacked: true },
                y: { grid: { color: gridColor }, ticks: { color: textColor, font: { size: 10 }, callback: function(val) { return formatCompact(val); } }, border: { display: false }, stacked: true }
            }
        }
    });
}


// ============================================================================
// COLUMN SETTINGS GEAR
// ============================================================================

const ASSETS_COLUMNS = [
    { key: 'name', label: 'Asset', default: true },
    { key: 'price', label: 'Price', default: true },
    { key: 'sparkline', label: '7d Chart', default: true },
    { key: 'holdings', label: 'Holdings', default: true },
    { key: 'value', label: 'Value', default: true },
    { key: 'change', label: '24h Change', default: true },
    { key: 'allocation', label: 'Allocation', default: true },
];

function getVisibleColumns() {
    const saved = localStorage.getItem('v2_visible_columns');
    if (saved) {
        try { return JSON.parse(saved); } catch(e) {}
    }
    return ASSETS_COLUMNS.map(function(c) { return c.key; });
}

function saveVisibleColumns(cols) {
    localStorage.setItem('v2_visible_columns', JSON.stringify(cols));
}

function initColumnSettings() {
    const tableHeader = document.querySelector('.v2-table-header');
    if (!tableHeader) return;

    // Check if gear already exists
    if (document.getElementById('colSettingsBtn')) return;

    const controls = tableHeader.querySelector('.v2-table-controls');
    if (!controls) return;

    const gearBtn = document.createElement('button');
    gearBtn.id = 'colSettingsBtn';
    gearBtn.className = 'v2-topbar-btn';
    gearBtn.title = 'Column visibility';
    gearBtn.style.cssText = 'position:relative;';
    setSafeHTML(gearBtn, '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 00.33 1.82l.06.06a2 2 0 010 2.83 2 2 0 01-2.83 0l-.06-.06a1.65 1.65 0 00-1.82-.33 1.65 1.65 0 00-1 1.51V21a2 2 0 01-4 0v-.09A1.65 1.65 0 009 19.4a1.65 1.65 0 00-1.82.33l-.06.06a2 2 0 01-2.83-2.83l.06-.06A1.65 1.65 0 004.68 15a1.65 1.65 0 00-1.51-1H3a2 2 0 010-4h.09A1.65 1.65 0 004.6 9a1.65 1.65 0 00-.33-1.82l-.06-.06a2 2 0 012.83-2.83l.06.06A1.65 1.65 0 009 4.68a1.65 1.65 0 001-1.51V3a2 2 0 014 0v.09a1.65 1.65 0 001 1.51 1.65 1.65 0 001.82-.33l.06-.06a2 2 0 012.83 2.83l-.06.06a1.65 1.65 0 00-.33 1.82V9c.26.604.852.997 1.51 1H21a2 2 0 010 4h-.09c-.658.003-1.25.396-1.51 1z"/></svg>');

    // Create dropdown
    const dropdown = document.createElement('div');
    dropdown.id = 'colSettingsDropdown';
    dropdown.style.cssText = 'display:none;position:absolute;top:100%;right:0;margin-top:6px;background:var(--v2-bg-dropdown);border:1px solid var(--v2-border);border-radius:8px;padding:8px;box-shadow:var(--v2-shadow-dropdown);z-index:200;min-width:160px;';

    const visible = getVisibleColumns();
    ASSETS_COLUMNS.forEach(function(col) {
        const label = document.createElement('label');
        label.style.cssText = 'display:flex;align-items:center;gap:6px;padding:4px 8px;font-size:12px;color:var(--v2-text-secondary);cursor:pointer;border-radius:4px;';
        const cb = document.createElement('input');
        cb.type = 'checkbox';
        cb.checked = visible.indexOf(col.key) !== -1;
        cb.dataset.colKey = col.key;
        cb.addEventListener('change', function() {
            var cols = [];
            dropdown.querySelectorAll('input[type="checkbox"]').forEach(function(input) {
                if (input.checked) cols.push(input.dataset.colKey);
            });
            saveVisibleColumns(cols);
            applyColumnVisibility();
        });
        label.appendChild(cb);
        label.appendChild(document.createTextNode(col.label));
        dropdown.appendChild(label);
    });

    gearBtn.appendChild(dropdown);
    controls.appendChild(gearBtn);

    gearBtn.addEventListener('click', function(e) {
        e.stopPropagation();
        dropdown.style.display = dropdown.style.display === 'none' ? 'block' : 'none';
    });

    document.addEventListener('click', function(e) {
        if (!e.target.closest('#colSettingsBtn')) {
            dropdown.style.display = 'none';
        }
    });

    // Apply on init
    applyColumnVisibility();
}

function applyColumnVisibility() {
    const visible = getVisibleColumns();
    const table = document.getElementById('assetsTable');
    if (!table) return;

    // Column index mapping
    const colKeys = ['name', 'price', 'sparkline', 'holdings', 'value', 'change', 'allocation'];

    // Hide/show columns in thead and tbody
    table.querySelectorAll('tr').forEach(function(row) {
        var cells = row.querySelectorAll('th, td');
        // Skip rows with colspan (loading skeletons, empty states)
        if (cells.length === 1 && cells[0].getAttribute('colspan')) return;
        if (cells.length < colKeys.length) return;

        colKeys.forEach(function(key, idx) {
            if (cells[idx]) {
                cells[idx].style.display = visible.indexOf(key) !== -1 ? '' : 'none';
            }
        });
    });
}


// ============================================================================
// DEMO MODE
// ============================================================================

function isDemoMode() {
    return localStorage.getItem('is_demo') === 'true';
}

function showDemoAlert() {
    showToast('This feature is disabled in demo mode', 'error');
}


// ============================================================================
// INIT HOOKS — called from DOMContentLoaded
// ============================================================================

// Add by-chain toggle and column settings when dashboard loads
(function() {
    var origLoad = window.onload;
    window.addEventListener('load', function() {
        // Only init these on the dashboard (index.html)
        if (document.getElementById('portfolioChart')) {
            initByChainToggle();
        }
        if (document.getElementById('assetsTable')) {
            initColumnSettings();
        }
    });
})();

// ============================================================================
// LOADING VISUAL — "blockchain propagation" network (WQ-0391)
// ============================================================================
// Animated canvas shown wherever a skeleton would be: nodes on a grid pulse,
// packets travel between them along links. Themed via CSS variables, respects
// prefers-reduced-motion, self-stops when hidden. Deliberately different from
// the mobile app's loader (web: network propagation; mobile: pulsing blocks).

const _chainLoaders = new Map();   // canvasId -> {raf, ctx, nodes, links, t0}

function _chainLoaderTheme() {
    const style = getComputedStyle(document.documentElement);
    return {
        accent: style.getPropertyValue('--v2-accent').trim() || '#00d26a',
        red: style.getPropertyValue('--v2-red').trim() || '#ff5252',
        node: style.getPropertyValue('--v2-text-muted').trim() || '#5a6475',
    };
}

function startChainLoader(canvasId, opts = {}) {
    // If a previous container wipe removed the canvas, re-create it BEFORE the
    // early return — otherwise the delayed start would silently do nothing.
    let canvas = document.getElementById(canvasId);
    if (!canvas && opts.host) {
        canvas = document.createElement('canvas');
        canvas.id = canvasId;
        canvas.style.cssText = 'width:100%;display:block;';
        opts.host.appendChild(canvas);
    }
    if (!canvas) return;
    stopChainLoader(canvasId);

    // Delay the visual: if data lands quickly the loader never appears at all
    // (prevents the animation flashing over an already-rendered chart).
    const delay = opts.delay != null ? opts.delay : 280;
    if (delay > 0) {
        const pending = { pending: null, raf: 0 };
        pending.pending = setTimeout(() => {
            _chainLoaders.delete(canvasId);
            _startChainLoaderNow(canvasId, opts);
        }, delay);
        _chainLoaders.set(canvasId, pending);
        return;
    }
    _startChainLoaderNow(canvasId, opts);
}

function _startChainLoaderNow(canvasId, opts = {}) {
    let canvas = document.getElementById(canvasId);
    if (!canvas) {
        // The host container may have been re-rendered (setSafeHTML wipes it):
        // re-create the canvas inside the original host so the loader survives.
        const hostId = canvasId.replace(/ChainLoader$/, '') + 'Host';
        const host = document.getElementById(hostId) || opts.host;
        if (!host) return;
        canvas = document.createElement('canvas');
        canvas.id = canvasId;
        canvas.style.cssText = 'width:100%;display:block;';
        host.appendChild(canvas);
    }
    stopChainLoader(canvasId);

    const parent = canvas.parentElement;
    const w = Math.max(120, (opts.width || parent?.clientWidth || 400));
    const h = Math.max(80, (opts.height || parent?.clientHeight || 240));
    const dpr = window.devicePixelRatio || 1;
    canvas.width = w * dpr;
    canvas.height = h * dpr;
    canvas.style.width = '100%';
    canvas.style.height = '100%';
    canvas.style.display = 'block';
    if (opts.absolute) {
        // Overlay mode (chart/donut): fill the sized parent
        canvas.style.position = 'absolute';
        canvas.style.inset = '0';
    } else {
        // In-flow mode (tables/panels): keep the element's own height so the
        // wrapper (which has no fixed height) doesn't collapse
        canvas.style.position = 'relative';
        canvas.style.height = (opts.height || 200) + 'px';
    }

    const ctx = canvas.getContext('2d');
    ctx.scale(dpr, dpr);

    // Node lattice: deterministic pseudo-random layout seeded per canvas
    let seed = 7;
    const rnd = () => { seed = (seed * 16807) % 2147483647; return seed / 2147483647; };
    const cols = Math.max(4, Math.round(w / 90));
    const rows = Math.max(2, Math.round(h / 90));
    const nodes = [];
    for (let r = 0; r < rows; r++) {
        for (let c = 0; c < cols; c++) {
            nodes.push({
                x: (c + 0.5) / cols * w + (rnd() - 0.5) * (w / cols) * 0.5,
                y: (r + 0.5) / rows * h + (rnd() - 0.5) * (h / rows) * 0.5,
                phase: rnd() * Math.PI * 2,
                speed: 0.6 + rnd() * 0.8,
            });
        }
    }
    // Links: connect each node to its 1-2 nearest neighbors
    const links = [];
    nodes.forEach((n, i) => {
        const near = nodes.map((m, j) => ({ j, d: Math.hypot(m.x - n.x, m.y - n.y) }))
            .filter(o => o.j !== i).sort((a, b) => a.d - b.d).slice(0, 2);
        near.forEach(o => {
            if (!links.some(l => (l.a === o.j && l.b === i))) links.push({ a: i, b: o.j });
        });
    });
    // Packets traveling along links
    const packets = Array.from({ length: Math.min(10, links.length) }, (_, i) => ({
        link: i % links.length,
        t: Math.random(),
        speed: 0.25 + Math.random() * 0.5,
        dir: Math.random() > 0.5 ? 1 : -1,
    }));

    const state = { raf: 0, t0: performance.now() };
    const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

    function frame(now) {
        const t = (now - state.t0) / 1000;
        const theme = _chainLoaderTheme();
        ctx.clearRect(0, 0, w, h);

        // Links: faint lattice
        ctx.lineWidth = 1;
        links.forEach(l => {
            const a = nodes[l.a], b = nodes[l.b];
            ctx.strokeStyle = theme.node;
            ctx.globalAlpha = 0.10;
            ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y); ctx.stroke();
        });

        // Nodes: pulsing
        nodes.forEach(n => {
            const pulse = reduced ? 0.5 : (0.5 + 0.5 * Math.sin(t * n.speed * 2 + n.phase));
            ctx.globalAlpha = 0.25 + pulse * 0.45;
            ctx.fillStyle = theme.node;
            ctx.beginPath(); ctx.arc(n.x, n.y, 2.5 + pulse * 2, 0, Math.PI * 2); ctx.fill();
        });

        // Packets: glowing dots with trails along links
        if (!reduced) {
            packets.forEach(p => {
                p.t += p.speed * 0.016;
                if (p.t > 1) { p.t = 0; p.link = (p.link + 1) % links.length; p.dir = Math.random() > 0.5 ? 1 : -1; }
                const l = links[p.link];
                const a = nodes[l.a], b = nodes[l.b];
                const tt = p.dir === 1 ? p.t : 1 - p.t;
                const x = a.x + (b.x - a.x) * tt;
                const y = a.y + (b.y - a.y) * tt;
                ctx.globalAlpha = 0.85;
                ctx.fillStyle = theme.accent;
                ctx.shadowColor = theme.accent;
                ctx.shadowBlur = 8;
                ctx.beginPath(); ctx.arc(x, y, 2.2, 0, Math.PI * 2); ctx.fill();
                ctx.shadowBlur = 0;
                // trail
                const back = Math.max(0, tt - 0.12 * p.dir);
                const bx = a.x + (b.x - a.x) * back;
                const by = a.y + (b.y - a.y) * back;
                ctx.globalAlpha = 0.30;
                ctx.strokeStyle = theme.accent;
                ctx.lineWidth = 1.4;
                ctx.beginPath(); ctx.moveTo(bx, by); ctx.lineTo(x, y); ctx.stroke();
            });
        }
        ctx.globalAlpha = 1;

        state.raf = requestAnimationFrame(frame);
    }
    state.raf = requestAnimationFrame(frame);
    _chainLoaders.set(canvasId, state);
}

function stopChainLoader(canvasId) {
    const state = _chainLoaders.get(canvasId);
    if (state) {
        if (state.pending) clearTimeout(state.pending);
        cancelAnimationFrame(state.raf);
        _chainLoaders.delete(canvasId);
    }
    const canvas = document.getElementById(canvasId);
    if (canvas) {
        canvas.style.display = 'none';
    }
}
