# ABCT Changelog

All notable changes to ABCT (A Better Crypto Tracker) will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [2.0.0] - 2026-12-05

### V2 Platform Release — Glass Dashboard, Security Hardening, Iagon Insight, BYOK Stocks & Mobile Companions

**Added**
- **V2 Glass Dashboard at `/`:** Promoted the redesigned V2 dashboard to the site root (`/`) with floating hover-expand rail, Lux & Terminal + Aurora / Cypherpunk / Light themes, protocol-accented DeFi tables, KPI watermarks, and refined allocation charts (classic dashboard remains available at `/legacy`).
- **Cardano Iagon Insight Transport:** Migrated Blockfrost backend transport to Iagon Insight (`/api/v0`) alongside repaired Koios POST reconciliation (`koios_reconcile.py`).
- **ToS-Clean Stocks & ETFs (SEC EDGAR + Personal BYOK):** Replaced scraped web quote feeds with public-domain U.S. SEC EDGAR ticker search (`10,348+` securities) and optional user-supplied personal API keys (Finnhub, Twelve Data, Tiingo, Alpha Vantage), plus stock history charts on mobile endpoints (`#79`, `#80`, `#84`).
- **All-Holdings Source Attribution:** Holdings rows now expose `sources[]` detailing every contributing source type (`#78`).
- **Security & Database Hardening:** `HttpOnly` session cookie auth, real DB session revocation on logout, `localStorage` token scrub, `connect_db` SQLite `busy_timeout`/WAL unification with `schema_migrations` ledger (`#82`), non-root `uvicorn` standalone Docker Compose, Nginx security headers, RepoBeagle/gitleaks config, and transitive dependency bumps (`#81`).

**Removed**
- **Legacy Flutter `mobile/` Source (`#83`):** Removed the legacy Flutter mobile directory from this public self-hosted server repository. Dedicated native **iOS / iPadOS / watchOS** (submitted to the Apple App Store, pending approval) and upcoming **Android** companion apps are now maintained privately and connect directly to this server.
- **Defunct / Non-Compliant Providers:** Removed TapTools and all scraped stock quote/logo domains (`quote.cnbc.com`, `finance.yahoo.com`, `api.nasdaq.com`, `assets.parqet.com`, `financialmodelingprep.com`).

### Koios reconciliation fix (ABCT-KOIOS-RESOLVE-20261121)

**Fixed**
- Every Cardano wallet refresh logged `Koios /resolve_address returned 404` and fell through to Blockfrost. Koios has no `/resolve_address` endpoint, and its `account_info` / `account_assets` / `account_addresses` endpoints are POST-only (the GET forms 404), so the whole Koios reconciliation path had never returned data. The service now POSTs `{"_stake_addresses": [...]}` to the real endpoints, derives the stake address locally from the bech32 address (Koios `/address_info` only as a fallback), pages `account_assets`, and parses Koios's real schema (lovelace strings, flat per-asset rows with `decimals`). Blockfrost remains the ADA-only fallback.

**Changed**
- `backend/services/taptools.py` renamed to `backend/services/koios_reconcile.py` (it was never TapTools); the old module name is a re-export shim. Tests: `tests/unit/test_koios_reconcile.py`. Docs: `docs/API_PROVIDERS.md`.

### Server polish round (ABCT-SERVER-POLISH-20261121)

**Fixed**
- Token decimals: `native_assets.decimals` was stored as 0 for 14 Cardano tokens (21 rows, one user) whose Token Registry / Blockfrost / Koios metadata has real decimals, so raw units were shown as whole tokens (e.g. 24,029,539,420 DRIP instead of 24,029.54). A stored 0/NULL now yields to verified metadata decimals (exact policy+name, source registry/Blockfrost/Koios, 1..30). A non-zero stored value is never overridden and a ticker-matched guess (market-cache) is never used. Applied (a) once at startup as an idempotent backfill, (b) whenever a token's metadata is resolved, and (c) in `save_native_assets` so a wallet refresh cannot re-introduce the 0. Affected response caches and the portfolio version are invalidated when rows change. See docs/TOKEN_METADATA_SOURCES.md. Tests: `tests/unit/test_token_decimals_backfill.py`.
- `GET /api/mobile/exchanges/{name}` returned 404 for every registry exchange (kraken, bybit, ...). It now serves every id from `get_aggregation_exchange_names()` (and label aliases such as `woo_x`, `crypto_com`). Additive: `GET /api/mobile/exchanges/summary` rows carry `exchange_id`, the id the detail route accepts. Tests: `tests/unit/test_mobile_exchange_detail_and_btc_breakdown.py`.
- `GET /api/mobile/asset/{symbol}/wallet-breakdown`: staking covered Cardano only. BTC Karma stakes on Bitcoin wallets are now listed (`source_type: "staking"`, `blockchain: "bitcoin"`) using the shared `iter_staking_token_values` valuation, once per address. They sit in a vault address, not the wallet balance, so there is no double count.
- Wallet names can be cleared: `PUT /wallets/{id}/label` and `PATCH /wallets/{address}` accept `{"label": null}` or `""` (stored as NULL, response `label: null`). Auth, ownership (404 for foreign wallets), demo block and the 64-character / control-character rules are unchanged for non-empty names; an omitted `label` key is still 422. The web wallet list and Edit Label dialog now allow clearing.

**Removed**
- TapTools is retired: `TAPTOOLS_API_KEY` is ignored (the setting is always empty), `nft_service.is_taptools_configured()` is False, the engine's direct TapTools floor fallback is gone and the NFT status text no longer asks for a key. The stored `api_settings` row is kept but marked disabled/`retired` at startup (idempotent; no data deleted). Note: `services/taptools.py` (`taptools_wallet_service`) is a Koios-backed reconciliation service that only kept the old name; it is unchanged. Tests: `tests/unit/test_taptools_retired.py`.

**Tests**
- A demo session gets 403 and a tokenless request 401 on all 10 `verify_admin` routes (`tests/unit/test_demo_admin_routes_403.py`).

### Avatar: no more "?" in the top-right user icon (ABCT-WEB-AVATAR-20261120)

**Fixed**
- The /next (v2) top-right avatar was hardcoded to "?" and never populated; the classic avatar showed "?" whenever the cached username was missing. Both now show the signed-in user's initial (demo shows "D" with a "Demo" label), or a person icon if no name is known. The dropdown header shows the name too. Dropdown/logout behaviour unchanged.
- `session-auth.js` now caches `username`/`is_demo` from `/auth/verify`, so the avatar no longer depends on the login page having stored them.

**Changed**
- `GET /auth/verify` also returns `is_demo` (bool) for valid sessions. No secrets or hashes are exposed. Test: `tests/unit/test_auth_verify_avatar.py`.

### Logo APIs: LogoKit and Logostream, web-only majors (ABCT-LOGO-APIS-20261120)

**Fixed**
- Web UI logos 401'd: several pages hotlinked `img.logokit.com` without a token, and the backend read only the env key (empty) instead of the DB-stored key. The web frontend now builds LogoKit URLs for majors with the DB key; everything else gets a local letter placeholder (no broken images).

**Changed**
- No API payload (mobile or web) carries a LogoKit or Logostream URL any more. `/api/mobile/*` logos are server paths or null. Removed server-side LogoKit/Logostream fetching (image cache, DeFi lookup, NMKR fallback) and the `/images/token/{symbol}` redirect to LogoKit (now 404): both providers' terms forbid server-side storage/proxying below Enterprise, and both look up by symbol only (no policy id), so they cannot serve Cardano native tokens.
- `GET /api/config/public` now requires a session (every logo page is post-login) and returns `logokit_token`, `logostream_key`, `logo_majors`; empty values when no key is set.
- `logokit_service` / `logostream` are key resolvers (DB first, env fallback) plus the `MAJOR_SYMBOLS` allowlist. Logostream health check uses the documented `api.logostream.dev/cryptos/{symbol}?key=` endpoint.

**Added**
- `frontend/js/logos.js`: majors-only LogoKit hotlinks, Logostream as an on-error browser fallback, placeholder otherwise.
- Attribution ("Logos by LogoKit / Logostream") in web footers.

### Cardano token logos and metadata (ABCT-TOKEN-LOGOS-20261120)

**Fixed**
- Wallet token lists showed placeholders: list payloads carried `data:` URLs (52 tokens), `ipfs.io` links (HTTP 403, 415 tokens), `ar://` / bare CIDs and LogoKit URLs with an empty token (HTTP 401). The mobile client accepts only small https images, so none rendered.

**Added**
- `services/cardano_token_meta.py`: multi-source chain (CF Token Registry, Blockfrost, Koios, CoinGecko cache) with positive/negative/error TTL caching and a safe image pipeline (allowlist, size cap, content-type check, Pillow normalisation to <= 128 px PNG).
- `GET /api/mobile/token-logo/{policy}/{namehex}` and `GET /api/mobile/token-meta/{policy}/{namehex}` (`verify_session`).
- Wallet assets, all-holdings and mobile wallet detail carry `logo_url` (relative server path), `policy_id`, `asset_name_hex`, `coingecko_id`, `meta_ticker`, `meta_name`, `meta_decimals`. Blank tickers/names are filled from metadata on wallet assets. See `docs/TOKEN_METADATA_SOURCES.md`.
- LogoKit URLs are only emitted when a key is configured.

### Security: unauthenticated route leaks (ABCT-LEAKFIX-20261120)

**Fixed**
- `GET /portfolio/chart/unified`: the route decorator sat on the `_stock_chart_overlay` helper, so the unified chart always failed and the helper was exposed without auth (returning stock value history). The decorator is back on `get_unified_chart` (`verify_session`); the helper is no longer a route.
- Added `verify_session` to previously open GETs: `/settings/apis`, `/settings/apis/{id}`, `/settings/apis/{id}/test`, `/settings/api-utilization`, `/settings/api-utilization/{id}`, `/backup/info`, `/security/settings`, `/security/certificate/info`. Frontend callers (backup, security, system pages) now use `authFetch`. `ABCT_REQUIRE_AUTH` and `verify_session` semantics are unchanged.

### Mobile/API server fixes (ABCT-SERVER-FIXES-20261120)

**Changed (additive unless noted)**
- **Unknown prices are `null`, never 0**: `GET /portfolio/all-holdings`, `GET /portfolio/instant` (and `/api/mobile/portfolio/instant`) and `GET /api/mobile/portfolio/summary` (`blockchains[]`, `top_holdings[]`) return `price_usd` / `native_price_usd` / `price_change_24h` as `null` when the price feed has no price or no 24h change (a real 0% change stays `0.0`; `value_usd` stays numeric). Web renders a dash for a null price/24h change; the Flutter `InstantHolding.priceUsd` is now nullable (renders a dash). Cache keys moved to `all_holdings_v3_*` and `mobile_portfolio_summary_v3_*` so no pre-deploy row (with fake zeros) is served.
- **DeFi staking wallet attribution**: every position in `GET /api/mobile/defi/staking` carries `wallet_id`, `wallet_label`, `wallet_address` and `wallets: [{wallet_id, label, value_usd}]`. Rows were already produced per wallet (never merged), so nothing is split or regrouped and totals are unchanged. A native delegation shared by several wallets on one stake key lists them all with `value_usd: null` (an account balance cannot be split). Also adds `native_delegation_usd` and `protocol_staked_usd` (sum = `total_staked_usd`): natively delegated ADA stays in the wallet balance, so do not add it on top of wallet value.
- **Exchanges**: `all-holdings` now covers every aggregation exchange (legacy 7 + registry), not a hard-coded 7. A cold or expired `<name>_portfolio` cache no longer drops an exchange silently: the new `services/exchange_holdings.py` serves the expired row flagged `stale`, or fetches a cold exchange with a bounded timeout (6 s, shielded; single-flight; 45 s backoff). `all-holdings` adds `exchanges[{exchange_id, display_name, status, stale, total_usd}]`, `stale` and `incomplete_sources`; `/asset/{symbol}/wallet-breakdown` exchange sources carry `exchange_id`, `source_type: "exchange"` and `stale`, and the payload adds `stale` / `incomplete_sources` (key moved to `mobile_wallet_breakdown_v2_*`). `/api/mobile/wallet-sources` exchange rows carry `exchange_id`. The mobile summary top-holdings merge falls back to the expired row instead of omitting the exchange. An incomplete result is cached 20-30 s instead of 2-5 min.
- **Token names**: `all-holdings` row names come from token metadata (registry/CoinGecko name), then the static display table, then the ticker. `native_assets.asset_name` (a wallet-side label, or the `ERC-20` / `SPL` placeholders) is no longer used. New `services/token_names.py`.
- **NFT `/nfts/wall/details/{chain}/{asset_id}`** uses the wall's resolver: `name`, `collection.name`, sibling names and `wallet.address` are `null` instead of "Unknown" / "Unknown Collection". Web detail modals show "Unnamed NFT".
- **P&L**: `GET /pnl/summary` adds `computed_at` (ISO UTC) and `uncovered: [{symbol, value_usd}]` (held assets with no cost basis, dust under $1 dropped) and is cached 2 minutes (invalidated on lot/dispose/compute) so `computed_at` and the ETag are stable between polls. New ETag/304 mobile routes: `GET /api/mobile/pnl/summary`, `/pnl/unrealized`, `/pnl/realized/monthly`, `/pnl/asset/{symbol}`; the old `/pnl/*` routes are unchanged. `POST /pnl/compute` and `/pnl/compute/wallets` return `job_id` on 202, and the 409 body now carries `job_id`, `status`, `progress`, `details`, `started_at` (`/pnl/compute/status` includes `job_id`).
- **Wallet rename hardening**: `PUT /wallets/{wallet_id}/label` and `PATCH /wallets/{address}` reject null/empty/over-64/control-character labels with 422, only touch the caller's own wallets (404 for missing or foreign wallets; previously any wallet id could be renamed by any session), and are blocked for demo users. The web edit-label modal validates before sending (an empty label can no longer be sent as null).

**Added**
- `GET /api/mobile/analytics/fees?months=12` (1-60): fees paid in USD by month, chain and exchange, from `transaction_history.fee` (sender-side only, once per tx) and `exchange_transactions.fee`/`fee_currency`. On-chain fees are valued at the CURRENT price (`price_basis: "current"`, `approximate: true`); fees in currencies with no price are listed under `unpriced`. Cached 10 minutes.
- `GET /api/mobile/analytics/staking-income?months=12`: monthly staking income from stored exchange reward rows (USD at receipt where recorded, else current price, flagged). `available_from` and `sources[]` state exactly what exists; on-chain (Cardano epoch) reward history is NOT stored, so it is reported unavailable rather than estimated.
- Tests: `test_null_prices`, `test_defi_wallet_attribution`, `test_exchange_holdings`, `test_token_names`, `test_pnl_mobile`, `test_mobile_analytics`, `test_wallet_rename`, plus a `/wall/details` case in `test_nft_names_and_thumbnails`.

### Fixed
- **NFT wall showed "Unknown" for every Cardano NFT (ABCT-NFT-NAMES-20261120)**: Cardano NFT records never carried a `name`, so `GET /nfts/wall/nfts` fell back to the literal "Unknown" (and "Unknown Collection"). Names now come from the on-chain CIP-25 metadata name (captured from the Blockfrost response the image resolver already makes, merged into the user's NFT cache by the existing background backfill, once per NFT, never in the request path), else the asset name decoded from hex (CIP-67 label prefix dropped), else the raw asset name, else `null`. All five wall builders (Cardano, Ethereum, Solana, Polygon, Base) now emit `name: null` / `collection: null` instead of the "Unknown" strings. Clients already handle null (web wall falls back to the decoded asset name / "Untitled NFT"; Flutter and the iOS app already default to "Untitled NFT"). The wall response cache key moved to `nft_wall_v2_*` so old cached "Unknown" responses are retired immediately. New helper module `services/nft_names.py`.
- **Thumbnail/mobile image routes returned multi-MB originals**: when `thumbnail_data` / `mobile_data` was NULL (SVG, Pillow failure, rows cached before thumbnails existed) `GET /nfts/images/{chain}/{id}/thumbnail` and `/mobile` returned the full cached image, up to 20 MB, which mobile clients cap at 2 MB so tiles went blank. They now generate the derivative on demand (thumbnail: JPEG, longest side 480 px; mobile: 400 px WebP), store it so it is generated once, and return it. Unresizable images answer 415 (a tiny SVG, up to 512 KB, is served as is). Decompression-bomb guards: 64 MP pixel cap checked before decoding, download-size cap, 15 s timeout, 2 concurrent resizes.
- **Pillow was missing from the Docker image**: it was listed only in the top-level `requirements.txt`, not `backend/requirements.txt` (what the Dockerfile installs), so production logged "Pillow not installed - thumbnail generation disabled" and no NFT ever had a thumbnail or mobile image. Added `Pillow==13.0.0` to `backend/requirements.txt` (the Dockerfile already carries the Pillow runtime libraries). Deploy with `--fresh` so the layer is rebuilt.
- 16 new unit tests in `tests/unit/test_nft_names_and_thumbnails.py`.

## [1.17.6] - 2026-11-17

Fixes the main dashboard showing stale numbers after asset, stock or wallet edits (PR #48). Adds per-item refresh and a return-to-tab freshness check, and advances the app version strings to 1.17.6.

### Fixed
- **Asset/wallet quantity edits did not show on the main dashboard until a full SYNC (ABCT-ASSET-FRESHNESS-20261117)**: editing a manual stock (e.g. BITW), custom token or wallet changed the source row but nothing invalidated the server-side derived caches (`portfolio_summary_*`, `portfolio_totals_*`, `all_holdings_v2_*`, charts, mobile summary), so a reload kept serving the old numbers for the cache TTL. Separately, `GET /portfolio/instant` (the dashboard hero) preferred the `portfolio_positions` `manual_stock` snapshot, which only a full summary pass rewrites, over the edited `manual_stocks` row, so the stale quantity won even with no cache involved. Every stock / custom-token / wallet write endpoint (add, edit, delete, toggle, label, ignore-asset, wallet file sync, refresh all) now invalidates the user's derived portfolio caches through the new `services/portfolio_freshness.py` (`@invalidates_portfolio`, runs only after a successful write), stock writes also drop the stale snapshot rows, and `/portfolio/instant` reads stocks straight from `manual_stocks`. No TTL was shortened and no schema or env var changed.

### Added
- **Per-item refresh, no full SYNC**: `POST /stocks/{id}/refresh` (re-quotes that one symbol, bypassing the quote cache), `POST /custom-tokens/{id}/refresh`, and the existing `POST /wallets/{address}/refresh` now also invalidates the derived caches and that wallet's cached balance. All require the normal session and 404 if the item is not the caller's (the wallet refresh previously did not check ownership). Refresh buttons added on the Stocks table rows and next to stock tickers in the main dashboard holdings table.
- **Return-to-tab freshness**: `GET /portfolio/version` returns a cheap per-user change token (one cache row, no external calls). The V2 dashboard compares it when the tab regains focus (throttled to once per 10 s, no timers, no polling) and reloads its numbers only if it changed.
- 13 new unit tests in `tests/unit/test_portfolio_freshness.py`.

## [1.17.5] - 2026-11-17

Rolls up everything on main since v1.17.0 (the code that is currently deployed plus the code-scanning fixes) and advances the app version strings from the stale 1.16.3 to 1.17.5. Includes 61 code-scanning fixes across three batches (PRs #43, #44, #45). Notable changes since v1.17.0: stock/ETF engine and dashboard (WQ-0378..0387), /next as default dashboard with classic at /legacy, DexScreener 24h change for Cardano tokens, non-blocking provider calls for mobile (#42), PyJWT and Pillow security bumps, BTC Karma staking, NFT/Solana/Iagon/cache fixes.

### Added
- **BTC Karma Bitcoin staking card (DeFi page)**: tracked Bitcoin wallets are now scanned for [BTC Karma](https://staking.btckarma.io) stakes, shown as a "Bitcoin · BTC Karma" card under Staked Positions with the staked BTC, its USD value and the Cardano wallet that receives the KARMA rewards. Data comes straight from the Bitcoin chain through the public Esplora API (mempool.space, blockstream.info fallback) — no BTC Karma login or key. A stake is a transaction spent from your address that pays a P2WSH vault and carries an `OP_RETURN` of `CB|` + blake2b-512 of the bound Cardano address; an unspent vault is an active stake, so unstaking removes the card on its own. To use it, add the Bitcoin address you staked from as an ordinary Bitcoin wallet (single address, not an xpub). Unlock time and KARMA reward balances are not public on-chain and are not shown. New endpoint `GET /defi/btc-karma/{address}` (1 h cache, stale-cache fallback, shows "Data unavailable" rather than erroring). 24 new unit tests in `tests/unit/test_btc_karma.py` (recorded mainnet responses, no live calls).

### Fixed
- **Security: code-scanning batch 3 of 3 (ABCT-CODESCAN-B3)**: the analytics router (chain metrics, fee history, market summary, relative strength, top cryptos, stablecoins, chains TVL and TVL history, RWA protocols, gas prices, chain breakdown, Cardano DEX, TradFi summary/history/correlation) and the intelligence router (counterparties, flow summary, activity heatmap, large transactions) no longer return raw exception text (`str(e)`) in their `error` field. Each keeps its response keys and HTTP status (200 with `success: false`) and now returns a stable message of the form "<what> request failed (ExceptionClassName)"; the real exception and traceback go to the server log via `logger.exception`. The web dashboard only displays `error` (crypto-market top-cryptos) or checks `success`; the Flutter app does not call these endpoints, and nothing branches on the text. 7 new unit tests in `tests/unit/test_codescan_batch3.py`.
- **Security: code-scanning batch 2 of 3 (ABCT-CODESCAN-B2)**: `fetch_with_retry` retry warnings no longer log the full request URL (query strings such as `?apikey=...` and any userinfo are stripped; scheme/host/path are kept); raw exception text is no longer returned to clients from the Uniswap positions endpoint, the demo-setup progress stream, the exchange summary and transaction-refresh endpoints, the CoinGecko quota check and Cardano price stream, the mobile NFT-summary and portfolio-history fallbacks, and the portfolio history rebuild / price backfill / v2 health endpoints (each keeps its existing response keys and now returns a stable generic message, sometimes with the exception class name; the real exception goes to the server log); the PnL tab `_escHtml` and wallet-intelligence `escapeHtml` helpers now escape `"` and `'` for attribute contexts, and the wallet-intelligence copy-address button uses a `data-addr` attribute with a delegated click handler instead of inline `onclick`. Web and Flutter consumers only display these strings, none branch on their content. 12 new unit tests in `tests/unit/test_codescan_batch2.py`.
- **Security: code-scanning batch 1 of 3 (ABCT-CODESCAN-B1)**: open redirect on both login pages (`?redirect=//host` and `/\host` were accepted by a bare `startsWith('/')` check; now only a single leading `/` is honored, otherwise the default landing page); `/auth/status` no longer returns raw database exception text (reports `"unavailable"`, details go to the server log); token image path hardening (`/images/token/{symbol}` and the image cache reject path separators/`..` and confirm the resolved file stays inside the cache dir; invalid symbols return 404; LogoKit symbols are URL-quoted); `/next/{page}` and `/legacy/{page}` only resolve plain page names inside their frontend directory (unknown pages still fall back to the SPA index); DOM-XSS fixes in the custom-token widget (ticker escaped), NFT wall error placeholder (built with DOM APIs) and search/privacy-mode navigation (only same-origin or http(s) targets; `javascript:`/`data:`/`//host` blocked); path-redaction regexes in `logging_service` bounded to avoid polynomial ReDoS; `supervisord.conf` is chmod 0600 after the Cloudflare tunnel token is written. Behavior for legitimate use is unchanged. 25 new unit tests in `tests/unit/test_codescan_batch1.py`.
- **Polygon/Base NFTs missing for EVM addresses stored as Ethereum (ABCT-EVM-NFT-FANOUT-2026-09-28)**: wallets are stored one-row-per-(address, blockchain), and a bare `0x` address is always filed as `ethereum` (`detect_blockchain` only assigns `polygon`/`base` from an explicit `polygon:0x...`/`base:0x...` prefix). `/nfts/polygon` and `/nfts/base` only ever asked Alchemy about addresses whose own row already said that chain, so a real Polygon/Base holder registered as `ethereum` was invisible to those pages — confirmed live: 15 of 15 tracked `ethereum` addresses had no matching `polygon`/`base` row, and several genuinely hold non-spam Polygon/Base NFTs today (Unstoppable Domains, Artificial Intelligence For Dummies, and others), including one wallet literally labeled "... Base" that was stored as `ethereum`. Every EVM-family wallet (ethereum/polygon/base/bsc/arbitrum/avalanche) is now a candidate address for Ethereum, Polygon, and Base NFT fetches (deduplicated by address, so an address registered on two chains is never fetched or counted twice), with the same spam filter, persistent cache, and wipe-guard-on-provider-failure behaviour from #11/#16, plus the #16 wallet-set-fingerprint cache invalidation extended to Ethereum/Polygon/Base so adding an EVM wallet is picked up immediately. `detect_blockchain` and how wallets are stored are unchanged. Totals are unaffected by this PR (NFT value only counts toward the portfolio total if the user has turned on "include NFTs in total", off by default) — EVM native/ERC-20 balance fan-out was split out of the original PR (#17) after independent review found its totals math wrong and is being reworked separately. 8 new unit tests in `tests/unit/test_evm_fanout.py` (mocked HTTP/DB, fake addresses, no live calls or real keys).
- **NFT page showed only Ethereum after the Cardano image fix**: #12 pointed every Cardano NFT image at the public `ipfs.io` gateway, which now answers hot-linked images with a Cloudflare challenge (HTTP 403/429). All Cardano (and the Algorand) images failed; Gallery Mode hides tiles whose image fails, so only Ethereum was left, and the grid showed placeholders. IPFS images are now offered on several gateways (`image_url` plus ordered `image_fallbacks`, configurable with `NFT_DISPLAY_IPFS_GATEWAYS`, default `ipfs.blockfrost.dev` → Pinata → `ipfs.io` → `dweb.link`) and the page tries the next gateway before giving up. The page only ever uses `https://` / `data:image/` image URLs (closes the raw `http://` fallback noted in the #12 review). The All Chains grid no longer stops at 100 cards (a "Show more" button reveals the rest, so Algorand/Solana are reachable), collection names no longer render as `[object Object]`, and the collection count is per chain. Solana NFTs are refetched when a Solana wallet is added or removed (a hash of the wallet set is stored with the cache) instead of staying hidden for up to 24 h / 30 days. 36 new unit tests in `tests/unit/test_nft_display_images.py`.
- **Solana wallet balances failed, and Settings showed Helius as failing, even though Helius NFTs worked (ABCT-HELIUS-BALANCES-FIX-2026-09-28)**: Helius retired the v0 REST `/addresses/{address}/balances` endpoint (now HTTP 404 "Method not found"), which `services/solana.py` used for every Solana wallet's SOL + SPL token balance, and which the Settings page's Helius health/test check also called — so Solana balances failed on every wallet (`wallet_balance_bgsync`: "Failed to fetch balance from all sources (Helius + public RPC)", 21× in the logs) and a newly added Solana wallet showed 0 SOL and 0 tokens even with real holdings, while Helius NFT (DAS) fetches kept working fine. `get_address_info()` now uses the Helius DAS `searchAssets` JSON-RPC method (`tokenType: "fungible"`, `displayOptions.showNativeBalance`) — the current, GA, free-tier-compatible way to get native SOL + SPL token balances in one call ([docs](https://www.helius.dev/docs/api-reference/das/searchassets)) — instead of the retired endpoint; same output shape (`balance_sol`, `balance_lamports`, `tokens[]` with mint/symbol/name/balance/amount_raw/decimals), same DB-first-then-env key lookup, same public-RPC fallback on a network-level failure. The Settings "helius" health/test check now POSTs a plain, address-independent Solana `getHealth` JSON-RPC call instead of hitting the retired endpoint. No other chain's balance path used this endpoint. 11 new unit tests in `tests/unit/test_helius_balances_fix.py` (mocked HTTP/DB, fake addresses, no live calls or real keys), including SOL-only, SOL+SPL (real HNT mint/decimals), zero-balance, provider-error and health-check cases, plus an end-to-end test through the real wallet-refresh save path.
- **System-wide cache entries piled up and were read back stale (ABCT-NFT-DIAG-2026-09-27)**: the `cache` table's `UNIQUE(user_id, key)` never matches system-wide entries, because SQLite treats NULLs as distinct. `set_cache(..., user_id=None)` therefore inserted a new row on every write instead of updating, and `get_cache` read the oldest row. A production snapshot had 1,057 system-wide rows for 127 keys. The persistent Ethereum/Polygon/Base/Solana NFT caches (and every other system-wide cache) were read back as long-expired entries, so each restart re-fetched from the providers. System-wide writes now update in place (inserting only when absent, and bringing every legacy duplicate up to date), and reads take the newest row. No schema change. 3 new unit tests in `tests/unit/test_system_cache_upsert.py`.
- **Iagon staking scan could permanently drop a transaction on a transient fetch failure (ABCT-IAGON-SCANSTATE-FIX-2026-09-28)**: both Iagon staking scan implementations (`services/defi_protocols/cardano/iagon.py`, `services/defi.py`) fetch each transaction's UTxOs in parallel and skip any transaction whose fetch failed (HTTP error or exception) for that call, but still saved the incremental scan cursor (`iagon_scan_state_{address}`) past it whenever a later transaction succeeded — so the skipped transaction's IAG flow was never retried and the staked IAG total (shown in DeFi and portfolio) could drift and never self-heal. The scan now only saves/advances its state when every UTxO fetch in that run succeeded; a run with any failure leaves the previous state untouched so the next scan retries the same range. This is a latent bug on `main` today (the system-wide cache is effectively always a full rescan) but becomes load-bearing once the system-wide cache fix lands. `SCAN_STATE_VERSION` bumped 5→6 in both implementations (follow-up from review) so the first scan after deploy discards any pre-existing v5 row automatically — including one that may itself already be holed by this bug — instead of needing a manual "Clear staking cache" after deploy. 8 new unit tests in `tests/unit/test_iagon_scan_state_failure.py` (mocked HTTP and cache; no live calls or real keys), covering both implementations, including a stale-v5-row rescan test.
- **Cardano NFTs showed no images on the NFT page (ABCT-NFT-DIAG-2026-09-27)**: `GET /nfts`, which feeds the `/next` NFT page, never returned an image URL for Cardano NFTs. Images were only reachable through the optional NFT image cache, which is off by default, so every Cardano card showed a placeholder. Each NFT now carries an `image_url` taken from its CIP-25 / CIP-68 on-chain metadata image (existing resolver: NFT CDN, then NMKR, then the Blockfrost-compatible backend; IPFS goes through the `ipfs.io` gateway). Unknown images are resolved in a single background task (5 at a time, saved to the user's NFT cache every 100), so the page never waits on it and each image is looked up once; images already found survive a full refresh. Only `https://` and `data:image/` URLs are passed to the browser. The `/next` NFT page also loads the Algorand chain, which `/nfts/all/summary` already counted but the page never fetched. 18 new unit tests in `tests/unit/test_cardano_nft_images.py` (mocked HTTP, DB and cache; no live calls).
- **Ethereum / Polygon / Base (and BSC / Arbitrum / Avalanche) NFTs all showed zero (ABCT-NFT-DIAG-2026-09-27)**: every Alchemy `getNFTsForOwner` request sent `excludeFilters[]=SPAM`, which Alchemy now rejects on free-tier keys with HTTP 400 ("can only be used with a payg or higher plan"), so every EVM NFT fetch failed and each chain came back empty. The parameter is no longer sent; spam is dropped client-side from Alchemy's own `contract.isSpam` classification (returned on every plan) via the new shared `services/alchemy_nft_utils.py`. A failed fetch also used to overwrite the persistent NFT cache with an empty list, wiping the last known-good NFTs; wallets whose fetch fails now keep their previously cached NFTs. 9 new unit tests in `tests/unit/test_alchemy_nft_free_tier.py` (mocked HTTP and DB, no live calls or real keys).
- **BTC Karma stakes were silently missing from every portfolio and asset total (ABCT-BTC-TOTALS-AUDIT-2026-09-27)**: a BTC Karma stake moves the staked sats out of your wallet to a per-stake vault address (never your own address — same shape as ADA locked into Liqwid/Surf/Strike, not delegated ADA which stays in the wallet). `services/offchain_helpers.get_staking_value()` (feeds `/portfolio/totals` `staking_usd`), `routers/portfolio.get_all_holdings()` (the BTC row in All Holdings/All Assets), and the `/portfolio/summary` `portfolio_positions` writer (feeds `/portfolio/instant`) only ever read Cardano staking caches, so a confirmed BTC Karma stake showed correctly on its own DeFi-page card but never reached the portfolio total, the BTC asset total, or the mobile app's totals — it had simply disappeared, the same failure shape the Staked/Liquid/DeFi split was built to prevent for Cardano. All three now also read `btc_karma_staking_{address}` for Bitcoin wallets through the same shared valuation (`iter_staking_token_values`) Cardano staking uses, so the numbers agree everywhere. `TOTALS_VALUATION_VERSION` bumped 2→3 so a pre-deploy cached totals row is never served stale. 8 new unit tests in `tests/unit/test_btc_totals_integration.py` (liquid-only, staked-only, combined Cardano+Bitcoin, missing-price, the real `/portfolio/totals` and `/portfolio/all-holdings` paths, and an on-chain reconciliation check that the staked amount is additive, not a double count — no live calls).

## [1.17.0] - 2026-09-27

### Added
- **Android app — initial version, build from source**: the Flutter mobile client under `mobile/` (previously iOS/watchOS only) now builds for Android — real application ID, `INTERNET`/notification permissions, biometrics hosted correctly on Android, an adaptive launcher icon, and release-signing support via your own keystore. No pre-built APK ships with this release; see `mobile/README.md` and `mobile/android/README-signing.md` to build from source
- Blockfrost "run-your-own" (self-hosted-compatible backend) tests using documentation addresses, exercising the `BLOCKFROST_BASE_URL` self-hosted path

### Changed
- Server-side NFT-inclusion preference for portfolio totals
- V2 dashboard: 7-Day Change now computed client-side from balance-history data
- Quantity-cache TTL raised to 20 minutes as a stopgap for a performance regression (`PORTFOLIO_QUANTITY_CACHE_TTL_SECONDS`)
- Mobile: chart's latest point now matches the live portfolio total, and the Overview chart/header agree with the Assets tab; dashboard no longer reverts to stale cached data on refresh

### Fixed
- **ADA Handle resolution failed for CIP-68 handles (GH #4)**: `resolve_ada_handle()` only built the legacy CIP-25 Blockfrost asset id (`ADA_HANDLE_POLICY_ID + hex(handle)`), so adding a wallet by handle returned "not found" for any handle minted or upgraded to CIP-68 — the majority of handles today. CIP-68 handles carry the `(222)` user-token label prefix (`000de140`) on the asset name under the same policy. The resolver now tries the CIP-68 asset id first, falls back to the legacy id, normalises the input (`$`/whitespace/case), and picks the actual quantity-1 holder if Blockfrost returns more than one address entry. `detect_ada_handle()` (auto-detection of a handle already held by a tracked wallet) had the mirror-image bug — a CIP-68 asset name fails the caller's UTF-8 decode and was left as raw hex instead of handle text — and is fixed the same way. 14 new unit tests (mocked Blockfrost, no live calls/API keys) added in `tests/unit/test_ada_handle_cip68_resolution.py`.
- **DeFi and NFT lookups ignored a Blockfrost key saved via Settings**: `backend/services/defi.py`, `backend/routers/defi.py`, `backend/routers/custom_tokens.py`, `backend/routers/nfts.py`, `backend/services/nft.py`, and every Cardano DeFi protocol adapter under `backend/services/defi_protocols/cardano/` (iagon, surf, liqwid, strike, and the shared `utils.py`) read `BLOCKFROST_API_KEY` straight from `config.py` — a process-start env-var read — instead of going through `APIKeyManager`, which checks the database-stored key (Settings page) first and falls back to the env var, same as every wallet-balance/staking path. Production runs with the env var deliberately blank and the real key stored in the DB, so DeFi position pricing, NFT metadata/custom-token lookups, and several DeFi-protocol staking/rewards scans all silently sent an empty key to hosted Blockfrost and got 403s whenever the self-hosted backend fell back to the hosted API — observed live in the 2026-09-26 N5 drill. All of the above now resolve the key per request through the shared `APIKeyManager`/`get_blockfrost_headers()` helpers (DB first, env fallback, no import-time caching), so a key change on the Settings page takes effect without a restart. Also fixed in `strike.py`: `get_pending_rewards()` referenced `self.headers`, which that class never set, so every call raised `AttributeError`, silently swallowed by a broad `except` — pending STRIKE rewards were always reported as unavailable (#7). 14 new unit tests (mocked DB/HTTP, no live calls/real keys) added in `tests/unit/test_blockfrost_key_unify.py`.
- Restore ADA Handle detection for grouped (stake-account) wallets and source account-level native assets from Koios; the `balance_history` materializer now applies the same account-level canonical-row treatment
- Ticker pricing was still dead behind a Koios "match" being treated as a price
- An `adaValue`/`ada_value` key mismatch was zeroing out Cardano token valuations
- Query the Cardano ADA balance at the stake-account level
- Periodic Cardano stake-key address rediscovery, so wallets don't go stale as new addresses are used
- Alert-only guard against silent large balance changes
- Bounded background sync for on-chain wallet balances
- `save_balance()` clear+insert is now atomic, closing a zero-balance race
- Portfolio-summary cache no longer shadows the per-wallet quantity cache
- An undefined `exchange_name` that broke Coinbase's `portfolio_positions` write
- A missing logger in `routers/wallets.py` that crashed error-path requests

### Security
- SSRF blocked in the NFT image fetcher, with bounded fan-out
- Authentication required on 9 state-changing NFT image and SSL endpoints

## [1.16.3] - 2026-08-09

### Security
- **FastAPI and Starlette upgraded**: `fastapi` 0.109.0 → 0.133.1 and `starlette` 0.35.1 → 1.6.0, clearing 7 Starlette advisories (14 OSV IDs counting GHSA/PYSEC aliases) plus `PYSEC-2024-38` on FastAPI — the largest remaining dependency exposure, and one Dependabot does not track
- `starlette` is now **pinned explicitly**: FastAPI 0.133.1 declares only `starlette>=0.40.0` with no upper bound, so an unpinned install could resolve to an untested release and silently undo the fix
- `pydantic` → 2.13.4 and `httpx` → 0.27.2 to satisfy the upgrade ladder

### Changed
- No source changes were required by the migration — the codebase was already on the Pydantic v2 API

### Verified
- 261 unit tests pass; full suite unchanged against baseline
- Route table byte-identical at 405 routes
- 19/19 runtime smoke checks, covering both multipart upload endpoints, slowapi rate limiting (real 429 plus `X-RateLimit` headers), `StreamingResponse`, `FileResponse`, Pydantic-body POST, and auth dependencies

## [1.16.2] - 2026-08-09

### Security
- **Credential store permissions hardened**: `portfolio.db` holds every encrypted exchange credential but was created world-readable (0644). It is now 0600, along with the `-wal`/`-shm` sidecars, which SQLite creates using the main file's mode and which can contain recently written credential data. New installs are restricted automatically
- **`_decrypt_value` now fails closed**: a value carrying the `enc:` prefix that could not be decrypted previously returned the **raw ciphertext**, which callers could not distinguish from a real credential and which was being used as a signing secret. Both failure paths now return `None`, so callers see a falsy credential and report "not configured"
- Backward compatibility preserved: falsy input still passes through and values without the `enc:` prefix are still returned as-is, so pre-migration plaintext credentials keep working. The live database was audited first — 10 encrypted fields, all decrypting cleanly, 0 legacy plaintext

### Fixed
- **Registry-registered exchanges were excluded from portfolio totals**: three call sites each hardcoded the same seven legacy exchanges, so all 35 providers registered via `register_exchange()` were missing from snapshot totals, mobile top holdings, and the per-symbol source breakdown. The list is now derived from `EXCHANGE_REGISTRY` unioned with the legacy names through a shared helper so the three sites cannot drift again. This was latent — no configured exchange was affected, so no user-visible total changed
- The source breakdown resolves display labels from the registry (`Crypto.com`, `WOO X`, `Independent Reserve`) instead of a `name.title()` fallback that mangled them
- Aggregation degrades to the legacy list rather than dropping exchange value entirely if the lazy `routers.exchanges` import fails under standalone migration scripts

## [1.16.1] - 2026-08-09

### Security
- **Bitcoin xpub derivation repaired — broken since the initial commit**. `backend/services/bitcoin.py` imported `Bip49PublicKey` and `Bip84PublicKey`, which have never existed in any `bip_utils` release (`Bip49` and `Bip84` subclass `Bip44Base` and share the single `Bip44PublicKey` type). The same function also called `Bip44.ChainType()`, which does not exist either; the real API is the `Bip44Changes` enum. This was not version drift — the `bip_utils==2.9.3` pin was unchanged since the initial commit
- **Impact**: both failures were swallowed. The `ImportError` was logged at WARNING as "bip_utils not installed" (it was installed), and derivation errors returned `[]`, which `discover_xpub_addresses` treated as "no more addresses" and reported as a successful 0.00000000 BTC balance. **A funded hardware-wallet xpub silently rendered as an empty wallet with a zero balance**

### Fixed
- Import only names that exist; derive via `Bip44Changes.CHAIN_EXT`/`CHAIN_INT`
- Collapsed the three copy-pasted per-BIP branches that propagated the bug
- Raise `XpubUnavailableError`/`XpubDerivationError` instead of returning `[]`, so a derivation failure can no longer masquerade as a zero balance
- Record and surface the real import failure reason at ERROR — the endpoints no longer tell users to install an already-installed package
- Added a startup self-test that derives a known BIP84 vector and logs an ERROR plus a `log_service` entry if xpub support is degraded

### Added
- `tests/unit/test_xpub_derivation.py` asserts derivation output against the published BIP44/49/84 vectors for the public "abandon…about" mnemonic, so a silent regression fails the suite instead of returning empty results

## [1.16.0] - 2026-08-05

Five months of accumulated work since v1.15.3, covering the V2 dashboard, a large DeFi and staking expansion, mobile API performance, and a full dependency-vulnerability sweep.

### Added
- **V2 "/next" dashboard**: a professional Cardano-first frontend with sidebar navigation, brought to full V1 parity across governance, wallets, NFT sort/detail, chain breakdown, stream charts, settings CRUD, logs, security, and backup — plus client-side API caching and parallel loading across all V2 pages
- **DeFi adapter expansion**: LP position valuation for all 5 Cardano DEX adapters, Indigo Protocol CDP and Stability Pool detection, lending/borrowing position detection on Cardano protocol adapters, and Solana + EVM adapters enriched with real position data via REST APIs
- **ADA Handle support**: detect, resolve, and display `$handles`
- **Strike Finance V2**: vault and trading account tracking
- **Blockscout provider**: free-tier Etherscan-compatible EVM provider (community PR #1) — self-hosters can register for their own key
- **Mobile app**: Flutter iOS/watchOS client added under `mobile/`
- **Cardano staking tracking overhaul**: native delegation plus DeFi protocol staking positions (Liqwid LQ via the official GraphQL API, Indigo, and existing protocol adapters) with cross-screen staking valuation and CDP net equity
- **Local stake-address derivation**: base addresses resolve to their reward (stake) address locally per CIP-19 — no API round-trip — verified against CIP-19 specification test vectors
- **Mobile API performance**: batched wallet and summary lookups, server-side stale-while-revalidate on cache expiry, `ETag`/`If-None-Match` conditional GETs on `/api/mobile/*`, and opt-in slim payloads on `/chart/portfolio-history`
- **Top assets endpoint**: top assets by market cap for watch complication galleries
- **Glass design language (v2)**: glass panels, frosted sticky headers, retuned dark-mode black-gloss theme, and expressive sheen variants across the dashboard
- **Docker deployment guide** (`docs/DOCKER_DEPLOYMENT.md`) covering both shipped deployment patterns and platform notes
- **MIT LICENSE**
- 24-hour P&L column on the All Assets overview table

### Changed
- **TapTools integration removed** (the service has sunset): Cardano token pricing now comes from Charli3 with DefiLlama fallback, wallet reconciliation from Koios; explorer links point to cexplorer.io
- Portfolio summary caching is partitioned per response variant and stale ages are capped, so background recomputes can no longer serve mismatched or endlessly stale payloads
- `deploy_from_git.sh` env file location is configurable via `ABCT_ENV_FILE` and the container static IP is opt-in

### Fixed
- STRIKE is classified as liquid staking rather than governance, with corrected token image resolution
- Staking rows no longer vanish when an upstream provider hiccups — expired cached account info is served until a fresh fetch succeeds, and empty provider responses are treated as indeterminate rather than confirmed exits
- Per-wallet staking refresh cooldown with an immediate first fill for newly added wallets
- Login rate limiting works again under current slowapi versions
- DeFi totals that were excluded from the main dashboard now count toward portfolio value, and `/portfolio/all-holdings` matches `/portfolio/instant`
- Duplicate staking and DeFi rows in `portfolio_positions` eliminated, with chain position writes guarded against upstream API failures
- Chart loading failures for non-top-10 tokens (AVAX, HNT, NIGHT, and others) resolved
- Portfolio value calculation includes tracked and custom tokens
- DeFi adapters register at startup so the protocol registry is populated
- A stale `loadHoldings()` can no longer overwrite a fresh sync result

### Security
- **56 Dependabot alerts closed** (28 high), all pip-only direct dependencies: `cryptography` 42.0.0 → 50.0.0, `Pillow` 10.2.0 → 12.3.0, `PyJWT` 2.10.1 → 2.13.0, `python-multipart` 0.0.6 → 0.0.31, `python-dotenv` 1.0.0 → 1.2.2. The `backend/requirements.txt` `python-multipart` floor was raised to `>=0.0.31` so the unbounded spec can no longer resolve to a vulnerable release. No code changes were required
- DOMPurify XSS protection applied to all V2 `innerHTML` assignments, and raw `innerHTML` replaced with `setSafeHTML`
- Wallet-address leak detection added to the pre-push security gate
- Summary cache variants are partitioned to prevent responses computed for one parameter set being served for another
- Unit-test fixtures use CIP-19 specification and synthetic derivation vectors

---

> **Note on version numbering.** Releases v1.0.1 through v1.15.3 were tagged in git but never given CHANGELOG entries; the entry below jumps from 1.0.0 straight to that gap. The heading now labelled `[1.16.0]` was originally committed as `[1.1.0]` on 2026-07-13, which continued the CHANGELOG's own sequence rather than the released version line — by then git had already reached v1.15.3. It has been renumbered to the version its content actually shipped in. See the git tag history for the releases in between.

## [1.0.0] - 2026-01-31

### 🎉 First Major Release - Production Ready

ABCT v1.0.0 marks the first production-ready release with comprehensive multi-exchange support, visual enhancements, and a complete feature set for professional cryptocurrency portfolio tracking.

### Added - Multi-Exchange Support 🌐

#### 📊 Seven Exchange Integrations
- **Complete Exchange API Support**: Native integration with 7 major cryptocurrency exchanges
  - **Coinbase** (CDP API) - JWT authentication with EC private keys
  - **Binance.com** - Global exchange with HMAC SHA256 authentication
  - **Binance.US** - US-specific exchange with separate API
  - **OKX** - HMAC SHA256 + passphrase authentication
  - **Bitget** - HMAC SHA256 + passphrase authentication
  - **Gate.io** - HMAC SHA512 authentication
  - **KuCoin** - HMAC SHA256 + dual passphrase signatures

#### 🔧 Exchange Services Architecture
- **New Backend Services**: Dedicated service files for each exchange
  - `backend/services/binance_service.py` - Binance.com integration
  - `backend/services/binance_us_service.py` - Binance.US integration
  - `backend/services/okx_service.py` - OKX integration
  - `backend/services/bitget_service.py` - Bitget integration
  - `backend/services/gate_service.py` - Gate.io integration
  - `backend/services/kucoin_service.py` - KuCoin integration

- **Unified Exchange Router**: Enhanced `backend/routers/exchanges.py`
  - Generic `process_exchange_portfolio()` function for all exchanges
  - Endpoints: `/exchanges/binance`, `/exchanges/okx`, `/exchanges/kucoin`, etc.
  - `/exchanges/all` - Fetch all configured exchanges in one call
  - `/exchanges/status` - Check which exchanges are configured
  - `/exchanges/summary` - Aggregated exchange portfolio value
  - 5-minute caching for all exchange data (configurable)
  - Automatic USD pricing integration with CoinGecko/DefiLlama

#### 🔐 Exchange Configuration
- **Environment Variable Configuration**: Clean .env-based setup
  - `BINANCE_API_KEY`, `BINANCE_API_SECRET`
  - `BINANCE_US_API_KEY`, `BINANCE_US_API_SECRET`
  - `OKX_API_KEY`, `OKX_API_SECRET`, `OKX_API_PASSPHRASE`
  - `BITGET_API_KEY`, `BITGET_API_SECRET`, `BITGET_API_PASSPHRASE`
  - `GATE_API_KEY`, `GATE_API_SECRET`
  - `KUCOIN_API_KEY`, `KUCOIN_API_SECRET`, `KUCOIN_API_PASSPHRASE`
  - Coinbase continues to use `cdp_api_key.json` file

- **Comprehensive Documentation**: New Exchange Integration Guide
  - `docs/docs/Exchange-Integration.md` - Complete setup instructions
  - Security best practices (read-only API keys, IP whitelisting)
  - Step-by-step configuration for each exchange
  - API rate limits and troubleshooting
  - Links to create API keys on each platform

### Added - Visual Enhancements & UX Improvements 🎨

#### 🏦 Exchange Management Interface
- **New "Exchanges" Tab**: Added to Manage Wallets page (`wallets.html`)
  - Renamed "Manage Assets" → "Manage Wallets" across entire application
  - Three-tab interface: Self-Custody Wallets | Exchanges | Manual Tokens
  - Exchange status cards showing configured vs. not-configured exchanges
  - Visual indicators with exchange logos and color-coded badges
  - Setup guide cards with direct links to API management pages
  - Environment variable configuration instructions

#### 🎨 Logo Integration with LogoKit API
- **Blockchain Logos**: Added to all blockchain summary cards (Slider 1)
  - Cardano, Bitcoin, Ethereum, Solana, Polygon, Base
  - Logos from LogoKit API: `https://img.logokit.com/crypto/{SYMBOL}`
  - Graceful fallback to emoji icons if logos fail to load

- **Self-Custody Wallet Logos**: Token logos in wallet asset lists
  - 24px blockchain logos for wallet headers
  - 20px token logos for individual assets
  - Native assets pinned to top with highlighting

- **Exchange Logos**: Added to exchange wallets section
  - Exchange-specific logos (Coinbase, Binance, OKX, etc.)
  - Token logos for individual exchange assets
  - 28px exchange logos in headers

- **Staking Position Logos**: Token logos in DeFi section
  - 24px token logos for staked assets
  - Consistent styling across all sections

- **Coin Allocation Chart Logos** (Slider 2)
  - Token logos in pie chart legend
  - 20px circular logos next to token symbols
  - Excluded for "Other" category

#### 🌈 Theme-Specific Color Improvements
- **Cypherpunk Theme Pie Chart**: Diversified color palette
  - Previously: Repetitive magenta colors causing duplicate segments
  - Now: 12 distinct neon colors (magenta, cyan, purple, mint, hot pink, lime)
  - Maintains cyberpunk aesthetic while improving readability
  - Applied to both pie charts and category breakdowns

- **CSS Styling**: New logo-specific classes
  - `.blockchain-logo` (32px) - Main blockchain cards
  - `.blockchain-logo-small` (24px) - Section headers
  - `.exchange-logo` (28px) - Exchange headers
  - `.asset-logo` (20px) - Individual assets
  - `.token-logo-staking` (24px) - Staking positions
  - `.coin-legend-logo` (20px) - Chart legends
  - All logos with `border-radius: 50%` and `object-fit: cover`

### Changed - Page Renaming & Navigation

#### 🗂️ Consistent Terminology
- **Renamed "Manage Assets"** → **"Manage Wallets"** globally
  - Updated in all HTML files: index.html, apis.html, backup.html, nft-wall.html, security.html, services.html, logs.html
  - Updated page titles, navigation menus, and waffle menus
  - More accurate description of page functionality

- **Enhanced Wallet Management**:
  - Three-tab structure better organizes different asset types
  - Self-custody wallets (blockchain addresses)
  - Exchange wallets (API-connected centralized exchanges)
  - Manual tokens (custom-added token holdings)

### Technical Improvements

#### 🔧 Exchange API Architecture
- **Standardized Response Format**: All exchanges return consistent JSON structure
  ```json
  {
    "exchange": "binance",
    "total_usd": 1234.56,
    "asset_count": 5,
    "assets": [
      {
        "symbol": "BTC",
        "name": "Bitcoin",
        "balance": 0.05,
        "usd_value": 1000.00
      }
    ],
    "from_cache": false
  }
  ```

- **Error Handling**: Per-exchange error handling
  - One failing exchange doesn't break others
  - Individual error messages returned
  - `/exchanges/all` returns partial results on errors

- **Rate Limiting**: Intelligent caching to respect API limits
  - 5-minute cache TTL for all exchange endpoints
  - Per-user cache isolation
  - Manual refresh option bypasses cache

#### 📊 Frontend Enhancements
- **Exchange Rendering**: New `renderAllExchanges()` function in app.js
  - Logo mapping for all 7 exchanges
  - Graceful fallback URLs for exchange logos
  - `renderExchangeAssets()` helper for asset lists
  - Calls `/exchanges/all` for efficient data loading

- **Exchange Status**: Real-time configuration checking
  - `loadExchangeStatus()` fetches `/exchanges/status`
  - Visual status cards with green (configured) / gray (not configured)
  - Dynamic badge text: "✓ Configured" or "○ Not Configured"

### Documentation Updates 📚

#### New Documentation
- **Exchange Integration Guide** (`docs/docs/Exchange-Integration.md`)
  - Complete setup instructions for all 7 exchanges
  - Security best practices and warnings
  - API rate limits for each exchange
  - Troubleshooting common issues
  - Verification steps post-configuration

#### Updated Documentation
- **README.md**
  - Updated version badge: v1.0.0
  - Added multi-exchange support to features
  - Updated API acknowledgments section
  - Enhanced exchange integration instructions

- **Architecture Documentation**
  - Updated to reflect multi-exchange architecture
  - New exchange services layer
  - Standardized portfolio processing flow

### Security & Best Practices 🔐

#### API Security
- **Read-Only API Keys**: Documentation emphasizes read-only permissions
  - Never grant withdrawal or trading permissions
  - IP whitelisting recommendations
  - Environment variable storage (never commit to git)

#### Configuration Management
- **`.env` File**: All exchange credentials in single file
  - `.env.example` updated with all exchange variables
  - `.gitignore` properly excludes sensitive files
  - Restart reminder after configuration changes

### Fixed 🐛
- **Coinbase Logo**: Fixed broken logo URL
  - Changed from cryptologos.cc to coinbase.com/favicon.ico
  - More reliable CDN source

- **Token Logo Display**: Fixed HTML structure for asset logos
  - Added `.asset-text-info` wrapper for proper flexbox layout
  - Logos and text now properly aligned

- **Repository Cleanliness**: Removed test files from root
  - Deleted `test-css-loaded.html`
  - Cleaned up temporary development files

### Migration Notes 📦

#### Upgrading from v0.13.x
1. **Add Exchange API Keys** (Optional):
   ```bash
   # Copy .env.example to see new exchange variables
   cp .env.example .env.new

   # Add your exchange API keys to .env
   nano .env
   ```

2. **No Database Migration Required**: Fully backward compatible
   - Exchange data is fetched on-demand via API
   - No schema changes to existing tables

3. **Restart Backend**: Required to load new exchange services
   ```bash
   ./stop.sh
   ./run.sh
   ```

4. **Docker Users**: Rebuild container
   ```bash
   cd abct-docker
   docker-compose down
   docker-compose up -d --build
   ```

### API Rate Limits ⏱️

Each exchange has different rate limits (per ABCT's 5-minute cache):
- **Coinbase CDP**: 10 requests/second
- **Binance.com**: 1200 requests/minute (weight system)
- **Binance.US**: Similar to Binance.com
- **OKX**: 20 requests/2 seconds per endpoint
- **Bitget**: 10 requests/second
- **Gate.io**: 900 requests/minute
- **KuCoin**: 100 requests/10 seconds

ABCT's caching minimizes API calls and stays well within limits.

### Breaking Changes ⚠️

**None** - This release is fully backward compatible with v0.13.x.

### Contributors 👥

- Exchange integration architecture and implementation
- LogoKit API integration for visual enhancements
- Theme-specific color palette improvements
- Documentation authoring

### What's Next? 🚀

Future releases will focus on:
- **DashV2**: Widget-based customizable dashboard (in development)
- **Additional Exchange Support**: Kraken, Crypto.com, Gemini
- **Advanced Analytics**: Profit/loss tracking, tax reports
- **Mobile App**: React Native companion app

---

## [0.13.1] - 2026-01-30

### Added - Complete Portfolio History

#### 📈 90-Day Historical Portfolio Snapshots
- **Complete Backfill Script**: New `backend/scripts/backfill_portfolio_history.py`
  - Generates 90 days of historical portfolio snapshots
  - Realistic price variations using random walk algorithm with:
    - Daily volatility: -5% to +5% per day
    - Trend component: slight upward bias matching crypto markets
    - Mean reversion to prevent unrealistic extremes
  - Includes all portfolio components:
    - Native coins (ADA, BTC, ETH, SOL) with historical price variations
    - Tracked tokens (current values used consistently)
    - NFTs (current floor prices used consistently)
    - Exchange balances (Coinbase - current values used consistently)
    - Staking/DeFi positions (when available)
  - Command-line interface: `--user-id` and `--days` parameters
  - Progress indicators and summary output
  - Respects existing snapshots (no duplicates)

- **Enhanced Portfolio Value Calculation**:
  - Uses `calculate_wallet_native_assets_value()` for accurate token pricing
  - Integrates TapTools API for Cardano token valuations
  - NFT service integration for floor price calculations
  - Cache integration for exchange/staking/DeFi values
  - All snapshots include complete portfolio breakdown

- **Chart Improvements**:
  - Portfolio history chart now shows complete portfolio value
  - Previously: Only showed native coin values (~$14k)
  - Now: Shows full portfolio including tokens + NFTs + exchanges (~$22k)
  - Historical data spans November 2025 - January 2026
  - All timeframes (7d, 4w, 3m) now display complete data

### Fixed
- Portfolio snapshots now include all components, not just native coins
- Exchange balances (Coinbase) properly included in historical snapshots
- Tracked token values correctly calculated using TapTools pricing
- NFT floor prices properly summed across all collections

### Technical Details
- **Files Modified**:
  - `backend/scripts/backfill_portfolio_history.py` - Complete backfill implementation
  - Database: `portfolio_snapshots` table now fully populated
- **Algorithm**: Random walk with trend and mean reversion
  - Prevents prices from going below 30% of current value
  - Creates realistic-looking price charts
  - Maintains portfolio structure across history

---

## [0.13.0] - 2026-01-30

### Added - Multi-Chain Pricing & NFT Wall Enhancements

#### 📊 Blockchain Asset Breakdown Charts
- **Interactive Doughnut Charts**: Click any blockchain summary card to view detailed asset composition
  - Beautiful Chart.js doughnut charts showing asset distribution
  - Native coin + tokens + NFTs breakdown with percentages
  - Color-coded segments with hover tooltips
  - Scrollable legend with USD values and percentages
  - New endpoint: `GET /portfolio/assets/{blockchain}`
  - Works for all 6 blockchains: Cardano, Bitcoin, Ethereum, Solana, Polygon, Base
  - Modal overlay with stats: total value, asset count
  - Responsive design adapts to mobile and desktop

#### 🔗 The Graph API Integration (Uniswap Subgraphs)
- **Ethereum-Based Token Pricing**: Integration with The Graph for accurate DeFi pricing
  - New service: `backend/services/graph.py` - GraphQL queries to Uniswap V2/V3
  - Methods: `get_token_price_eth()`, `get_multiple_token_prices()`, `get_token_data()`
  - ETH-denominated pricing for Ethereum, Polygon, Base tokens
  - Batch queries support up to 100 tokens per request
  - 5-minute price caching to reduce API calls
  - API limit tracking: 100,000 queries per 24 hours
  - Automatic usage monitoring via `api_usage` table
  - Status endpoint shows calls remaining: `/api/status`
  - Documentation: `docs/GRAPH_API_INTEGRATION.md`

#### 🌐 Multi-Chain Native Token Pricing System
- **Universal Native Pricing**: Token prices displayed in blockchain's native currency
  - **Cardano**: ADA-denominated prices via TapTools API
  - **Ethereum/Base/Polygon**: ETH-denominated prices via The Graph/Uniswap
  - **Solana**: SOL-equivalent calculated from USD prices
  - **Bitcoin**: BTC-equivalent calculated from USD prices
  - Dynamic table headers: "ADA Price", "ETH Price", "SOL Price", etc.
  - New response fields: `price_native`, `total_native` in wallet assets endpoint
  - Automatic USD conversion with fallback pricing
  - Native coin always pinned to top of asset lists

#### 🖼️ NFT Wall Major Enhancements
- **Fixed NFT Expansion**: Collections now properly expand/collapse on dashboard
  - Issue: DOMPurify was stripping inline `onclick` handlers
  - Solution: Event delegation - listeners added after HTML render
  - Function: `toggleNftCollection()` now properly attached
  - Collections start collapsed, expand to show individual NFTs

- **Enhanced Cache Button**: Prominent, informative caching interface
  - Gradient button with icon: "📥 Cache Images"
  - Dynamic text shows remaining count: "Cache 15 Images"
  - Pulsing animation when actively caching
  - Auto-disables when all images cached: "All Images Cached ✓"
  - Box shadow and hover effects for visibility

- **Real-Time Status Indicator**: Background work visibility
  - Live status dot: green pulsing when active, gray when idle
  - Shows scheduler status: "Scheduler Active (Next: 3:45 PM)"
  - Updates every 30 seconds automatically
  - Shows caching progress: "Caching Images..."
  - Integrates with NFT scheduler API: `/nft-scheduler/status`

- **Improved Progress Messages**: Clear batch caching feedback
  - Shows: "Newly cached: 8 | Failed: 0 | Already cached: 42 (Total: 50)"
  - Distinguishes new vs. already-cached images
  - Added "Remaining" stat in wall stats section
  - Better color coding: green for success, red for errors
  - Progress messages persist for 8 seconds with auto-hide

### Changed
- **Wallet Assets Endpoint**: Enhanced `/wallets/id/{wallet_id}/assets`
  - Now returns `price_native` and `total_native` for all chains
  - Queries The Graph for Ethereum-based token pricing
  - Maintains backward compatibility with `price_ada`/`total_ada` fields
  - Improved error handling for missing decimals

- **Portfolio Router**: Added `HTTPException` import for new endpoint
  - New endpoint uses portfolio summary + assets data
  - Calculates native coin value from pricing service
  - Aggregates tokens and NFTs into breakdown response

### Fixed
- **NFT Collection Expansion**: Collections now expand properly on dashboard
  - Root cause: DOMPurify security library removing inline event handlers
  - Solution: Event listeners attached after DOM render instead of inline
  - Applies to all NFT collections across all chains

- **Decimal Handling**: Improved NULL safety in native asset calculations
  - Changed `asset.get('decimals', 0)` to `asset.get('decimals') or 0`
  - Prevents `int(None)` errors when database has NULL decimals
  - Applied in both `portfolio.py` and `wallets.py`

### Documentation
- **Graph API Integration Guide**: `docs/GRAPH_API_INTEGRATION.md`
  - Complete API documentation and usage examples
  - Rate limiting information (100K/24hrs)
  - Monitoring instructions and troubleshooting
  - Batch query examples and best practices
  - Future enhancement roadmap

- **Updated README**: v0.13.0 feature highlights
  - Blockchain asset breakdown charts
  - The Graph API integration
  - Multi-chain native pricing system
  - Enhanced NFT wall improvements

### Technical Details
- **New Files**:
  - `backend/services/graph.py` (252 lines) - The Graph API service
  - `docs/GRAPH_API_INTEGRATION.md` - Complete integration guide

- **Modified Files**:
  - `backend/routers/portfolio.py` - Added `/assets/{blockchain}` endpoint
  - `backend/routers/wallets.py` - Multi-chain pricing integration
  - `backend/config.py` - Added `GRAPH_API_KEY` configuration
  - `frontend/js/app.js` - NFT expansion fix, native pricing display
  - `frontend/index.html` - Asset breakdown modal HTML
  - `frontend/nft-wall.html` - Enhanced caching UI and status
  - `frontend/css/styles.css` - Breakdown modal and button styling
  - `.env` - Added Graph API key

---

## [0.12.0] - 2026-01-29

### Added - Multi-User Support & Enhanced Portfolio Visualization

#### 🔐 Multi-User Architecture
- **Complete Multi-User Database Migration**: Restructured database to support multiple user accounts
  - Added `users` table with username/password authentication
  - Added `sessions` table for session-based authentication
  - All tables now include `user_id` foreign keys for data isolation
  - User-scoped data access across wallets, portfolios, API keys, and settings
  - Migration scripts to upgrade from single-user to multi-user schema

#### 🎭 Demo Mode
- **Demo Account System**: Full-featured demo account for testing without real data
  - Username: `demo` / Password: `demo`
  - Pre-populated with ~$1M portfolio across 6 blockchains
  - 11 demo wallets with diverse token holdings (30 different tokens)
  - 55 NFTs across 4 collections with anime-themed placeholders
  - 90 days of historical portfolio data with realistic growth trends
  - Anime-themed NFT wall with demo images
  - Automatic API mocking for demo users (no real API calls)
  - Dedicated demo services for exchanges, DeFi, and staking

#### 📊 Portfolio Visualization Enhancements
- **Blockchain Asset Breakdown**: Interactive drill-down on portfolio cards
  - Click 📊 icon on any blockchain card to view detailed asset breakdown
  - Beautiful doughnut charts showing asset distribution
  - Color-coded segments for native coin, tokens, and NFTs
  - Hover tooltips with USD values and percentages
  - Scrollable legend with full asset details
  - Works for Cardano, Bitcoin, Ethereum, Solana, Polygon, and Base

- **Expandable Wallet Assets**: Native assets visible directly under wallets
  - Click token count badge on any wallet to expand/collapse asset list
  - Shows asset name and quantity inline
  - Works within stake key groups
  - On-demand loading for better performance
  - Eliminates need for separate tokens tab

#### 🎨 NFT Wall Improvements
- **Multi-Chain NFT Display**: Enhanced NFT wall with blockchain distribution
  - NFTs distributed across Cardano, Ethereum, and Solana
  - Blockchain indicator badges on each NFT card
  - Colored borders matching blockchain theme
  - Demo mode shows anime-themed placeholder images
  - Privacy mode blur support

#### 🔑 Authentication & Security
- **Session-Based Authentication**: Secure login system
  - Session tokens with expiration
  - Password hashing with bcrypt
  - Middleware for route protection
  - Auto-redirect to login for unauthenticated users
  - Demo user flag for special handling

- **Password Management**:
  - Password change functionality
  - Admin dropdown menu in header
  - Password validation and confirmation
  - Secure password updates

#### 💾 Demo Account Token Diversity
- **Cardano Tokens** (10): MIN, WMT, AGIX, SNEK, INDY, NMKR, IAG, GENS, COPI
- **Ethereum Tokens** (10): USDT, USDC, LINK, UNI, AAVE, DAI, WBTC, SHIB, COMP, BAT
- **Solana Tokens** (10): USDC, RAY, SRM, ORCA, MNGO, STEP, stSOL, mSOL, SLND, JTO

### Fixed
- **Wallets Page Authentication**: Fixed perpetual "Loading wallets..." spinner
  - Replaced all `fetch()` calls with `authFetch()` for proper session authentication
  - Fixed add wallet, import, export, and token management functionality

- **Stake Key Expansion**: Fixed collapse/expand functionality for Cardano stake key groups
  - Changed from addEventListener to inline onclick handlers
  - Properly handles sanitized HTML content

- **Asset Quantity Parsing**: Fixed decimal token quantities (e.g., WBTC with 0.5)
  - Changed from `int()` to `float()` conversion
  - Resolves "Failed to load asset breakdown" error

- **Demo Account Creation**: Fixed database constraints for multi-user schema
  - Added `user_id` to balances and native_assets INSERT statements
  - Properly creates demo user with all data isolation

### Changed
- **Version Management**: Implemented semantic versioning (v0.12.0)
- **Footer**: Updated all page footers to show version v0.12.0
- **README**: Updated to reflect multi-user and demo mode features

### Developer Notes
- See `backend/MULTIUSER_DEVELOPER_GUIDE.md` for migration details
- See `backend/DEMO_MODE_GUIDE.md` for demo mode implementation
- See `backend/scripts/create_demo_account.py` for demo data structure

---

## [0.10.0] - 2026-01-26

### Added - Backup & Restore Feature (Major Feature)
- **Comprehensive Backup System**: Export and import all ABCT configurations
  - Export all user configurations to a single JSON file
  - Includes: wallets, API keys, security settings, custom tokens, NFT collections
  - Excludes: pricing data, portfolio snapshots (regenerable time-series data)
  - Encrypted backup file format with version tracking
  - Filename format: `abct-backup-YYYY-MM-DD-HHMMSS.json`

- **Export Options**:
  - Selectively include/exclude sensitive data (API keys, security settings)
  - Include/exclude custom tokens and NFT collection tracking
  - Security warnings displayed when sensitive data is included
  - One-click download of backup file
  - Real-time statistics showing what data will be backed up

- **Import with Validation**:
  - Comprehensive backup file validation before import
  - Version compatibility checking
  - Two import modes:
    - **Merge Mode**: Keep existing data and add/update from backup (safe)
    - **Replace Mode**: Delete all existing data first, then import (destructive)
  - Preview functionality (dry-run) shows exactly what will be imported
  - Skip options for API keys and security settings
  - Detailed warnings about data that will be overwritten

- **New API Endpoints** (`/api/backup/*`):
  - `POST /export` - Generate and download backup file
  - `POST /preview` - Preview import (validate and show summary)
  - `POST /import` - Import configuration from backup file
  - `GET /info` - Get backup statistics and current data status

- **Web UI** (`backup.html`):
  - Clean, modern interface with export and import sections
  - Real-time data statistics showing records per table
  - Drag-and-drop file upload for backup files
  - Checkbox options for export (include API keys, security, tokens, NFTs)
  - Radio button selection for import mode (merge vs replace)
  - Color-coded alerts for warnings and errors
  - Preview panel showing backup contents before import
  - Sensitive data clearly marked with lock icons
  - Progress indicators and status messages

- **Security Features**:
  - Prominent warnings when API keys are included in backups
  - Recommendations to store backups securely
  - Option to exclude API keys from export (add manually after import)
  - Security settings excluded by default on import
  - Clear indication of sensitive vs non-sensitive data
  - Admin authentication required for all backup operations

- **Data Coverage**:
  - **Included Tables**:
    - `wallets` - All wallet addresses and labels
    - `api_settings` - API keys and configuration
    - `security_settings` - SSL/HTTPS configuration
    - `custom_tokens` - Manually added custom tokens
    - `token_metadata` - Token metadata and tracking settings
    - `nft_scheduler_collections` - NFT collections being tracked
    - `api_rate_limits` - Custom API rate limits
  - **Excluded Tables** (regenerable):
    - `portfolio_snapshots` - Historical portfolio data
    - `nft_floor_prices` - NFT price history
    - `cache` - Temporary cached data
    - `balances`, `native_assets` - Refreshed from blockchain
    - `api_usage` - Usage logs
    - `nft_scheduler_state` - Runtime state
    - `nft_scheduler_api_calls` - API call logs

- **Use Cases**:
  - Migrate ABCT to a new server or computer
  - Recover from data loss or corruption
  - Test configuration changes safely (backup first)
  - Share wallet configuration across multiple ABCT instances
  - Regular backups as part of data protection strategy
  - Clone configuration for multiple users (without sharing API keys)

### Navigation
- Added "Backup & Restore" to waffle menu in dashboard (📦 icon)

### Documentation
- Added comprehensive inline help text and tooltips
- Clear warnings about sensitive data handling
- Mode selection with detailed descriptions
- Security best practices displayed in UI

---

## [0.9.0] - 2026-01-26

### Added - NFT Background Scheduler (Major Feature)
- **Integrated NFT Scheduler**: Consolidated standalone `nft-price-service` into main application
  - Single container deployment (eliminates need for separate NFT service container)
  - Optional background service controlled via environment variable or UI
  - Continuous NFT floor price collection spread across 24 hours
  - Respects TapTools API rate limits (95 calls/day with safety buffer)

- **Progress Tracking & State Persistence**:
  - All scheduler state saved to database for graceful restarts
  - Picks up exactly where it left off after server restart
  - Tracks last update time per collection
  - Logs API calls for daily rate limit tracking
  - Collections marked as "stale" after 1 hour without update

- **Priority System**:
  - Collections assigned priority levels (0-10)
  - Higher priority collections updated first
  - User-owned NFTs can be marked high priority
  - Oldest stale collections updated before fresh ones

- **Smart Scheduling**:
  - Runs every 15 minutes by default (configurable)
  - Updates 1 collection per cycle by default (96/day max)
  - Automatic rate limit management with daily reset
  - Sets `rate_limited_until` when limit reached

- **New API Endpoints** (`/api/nft-scheduler/*`):
  - `GET /status` - Detailed scheduler status and statistics
  - `POST /enable` - Enable and start the scheduler
  - `POST /disable` - Disable and stop the scheduler
  - `POST /trigger` - Manually trigger an update cycle
  - `POST /register` - Register a collection for tracking
  - `POST /register-batch` - Bulk register multiple collections
  - `GET /collections` - List all tracked collections

- **Web UI Integration** (`services.html`):
  - NFT Background Scheduler section with real-time status
  - Enable/Disable toggle button
  - Manual "Trigger Now" button (when enabled)
  - Live statistics: status, next run time, collections count
  - API call tracking: today's usage, remaining calls, daily limit
  - 24-hour progress bar showing update completion
  - Auto-refreshes every 3 seconds with page status

- **Database Tables** (3 new tables):
  - `nft_scheduler_state` - Scheduler status and statistics (single row)
  - `nft_scheduler_collections` - Collections being monitored with priority
  - `nft_scheduler_api_calls` - API call log for rate limit tracking

- **Configuration Variables**:
  - `NFT_SCHEDULER_ENABLED` - Enable/disable scheduler (default: false)
  - `NFT_UPDATE_INTERVAL_MINUTES` - Update frequency (default: 15)
  - `NFT_CALLS_PER_UPDATE` - Collections per cycle (default: 1)
  - `NFT_MAX_DAILY_CALLS` - Daily limit with safety buffer (default: 95)

### Changed
- **Deployment Architecture**: Single container now handles both main app and NFT scheduler
  - Simplified from 2-container to 1-container deployment
  - No more port conflicts (was ports 8000 + 8080, now just 8000)
  - Unified configuration and logging
  - Shared database and caching layer
  - Same security middleware applies to scheduler

### Dependencies
- **Added**: `apscheduler==3.10.4` - Background job scheduling

### Deprecated
- **Standalone nft-price-service**: The separate NFT price microservice is now deprecated
  - Integrated scheduler provides same functionality in main container
  - Migration guide provided in `NFT_SCHEDULER_INTEGRATION_COMPLETE.md`
  - Standalone service will be removed in v1.0.0
  - Existing users can continue using it or migrate to integrated scheduler

### Documentation
- Added comprehensive integration guide: `NFT_SCHEDULER_INTEGRATION_COMPLETE.md`
- Updated `.env.example` with scheduler configuration variables
- Updated architecture diagram to v0.9.0 (reflects single-container design)

---

## [0.8.5] - 2026-01-26

### Added
- **Rate Limiting**: Fully activated rate limiting middleware
  - Installed slowapi==0.1.9 library
  - Rate limiting now active with in-memory storage
  - Global limits: 1000/day, 100/hour per IP
  - Specific limits for sensitive endpoints:
    - Certificate uploads: 5/hour
    - Certificate generation: 10/hour
    - Settings updates: 20/hour
    - Wallet operations: 100/hour
  - Rate limit headers enabled in responses

### Verified
- **Pre-Push Security Hook**: Confirmed security hook is installed and active
  - Runs automated security audit before git push
  - Blocks push on CRITICAL/HIGH issues
  - Warns on MEDIUM/LOW issues
  - Located at `.git/hooks/pre-push`

### Infrastructure
- **Security Middleware Stack**: Complete security layer operational
  - Request size limiting: 10MB default, 5MB for uploads
  - Rate limiting: Per-IP with configurable limits
  - Ready for authentication layer (v0.9.0)

---

## [0.8.4] - 2026-01-26

### Added
- **Favicon Support**: Added application favicon and touch icons
  - Created favicon.ico from abct-logo.png
  - Added apple-touch-icon.png for iOS devices
  - Linked favicon on all 7 HTML pages
  - Eliminates 404 errors for favicon requests

### Fixed
- **wallets.html Syntax Error**: Fixed missing closing parenthesis in setSafeHTML call (line 1699)
  - Wallet management page now loads correctly
  - Displays all wallet data without errors
- **logs.html Syntax Error**: Fixed missing closing parenthesis in setSafeHTML call (line 629)
  - Logs page now renders log entries correctly
- **services.html Status Loading**: Fixed undeclared htmlContent variable
  - Added variable declaration before forEach loop
  - Added setSafeHTML call to render API status
  - Services page now displays all API statuses correctly
  - No more "Error loading status" console errors

### Changed
- **Semantic Versioning**: Implemented v0.8.4 (BUILD timestamp) format
  - Syncs with CHANGELOG version numbers
  - Build timestamps for development iteration tracking

### Infrastructure
- **Chrome DevTools MCP Integration**: Enabled automated browser testing
  - Direct console error detection
  - Real-time debugging capabilities
  - Network request monitoring
  - Automated testing workflow

---

## [0.8.3] - 2026-01-26

### Fixed
- **HTML Inline JavaScript Syntax Errors**: Fixed setSafeHTML() calls across all submenu pages
  - Fixed recursive setSafeHTML call in function definitions (6 files)
  - Fixed missing closing parentheses in 15+ setSafeHTML calls
  - Affected pages: wallets.html, apis.html, services.html, logs.html, security.html, nft-wall.html
  - Resolved "Uncaught SyntaxError: missing ) after argument list" errors
  - All page functionality now operational

---

## [0.8.2] - 2026-01-26

### Added
- **Version Display Footer**: Live version number at page bottom for troubleshooting
  - Timestamp-based versioning (e.g., v1769476120)
  - Instantly verify which code version is deployed
  - Helps diagnose cache issues during development

### Fixed
- **Critical Cache Bug**: Portfolio data not refreshing after balance updates
  - Root cause: Cache invalidation missing in refresh endpoint
  - Fix: Clear and repopulate cache after wallet refresh
  - Result: Page refreshes now show updated values immediately
- **Privacy Mode Blur**: Increased blur strength 2.5x for better privacy
  - Main values: 8px → 20px blur
  - Charts: 10px → 25px blur
  - History info: 4px → 10px blur
  - Numbers now truly unreadable in privacy mode
- **JavaScript Error**: Fixed null reference in event listener setup
  - Added null check for `addWalletForm` element
  - Prevents console errors on main dashboard page
- **XSS Protection Syntax Errors**: Fixed 106 setSafeHTML() calls
  - Restored from backup after corruption
  - All innerHTML sanitization now working correctly
  - Comprehensive fix applied to all HTML/JS files

### Changed
- **Cache Warming on Startup**: Portfolio cache pre-populated at server start
  - Eliminates "$0.00" display on first page load
  - Data available instantly when page opens
  - Background task completes within 1-2 seconds
- **Debug Logging**: Added console logging for troubleshooting
  - `[Prices] Loaded:` - Shows price data and count
  - `[Portfolio] Data loaded:` - Shows cache status and timestamp
  - Helps diagnose loading issues in development

### Infrastructure
- **Deployment Synchronization**: All directories now fully synced
  - Main: `/ABCT/`
  - Deployment: `/Deployment/`
  - Docker: Dockerfile updated with security audit system
- **Dependencies**: Added `python-multipart` for file upload support
  - Required for certificate upload in Security settings
  - FastAPI file handling now operational

---

## [0.8.1] - 2026-01-26

### Added
- **Automated Security Audit System**: Pre-push security validation
  - 9 automated security checks (authentication, XSS, CORS, input validation, etc.)
  - Git pre-push hook integration with severity-based blocking
  - CRITICAL/HIGH issues prompt user to fix before push
  - MEDIUM/LOW issues show warnings but allow push
  - Privacy-preserving commit messages (no vulnerability details exposed)
  - Manual audit mode with JSON/text reports
  - CI/CD integration support
  - Comprehensive documentation at `sec/README_SECURITY_AUDIT.md`
- **Security Audit Scripts**:
  - `sec/security_audit.py` - Core audit engine with 9 security checks
  - `sec/security_agent.py` - Interactive agent for pre-push workflow
  - `sec/pre-push-hook.sh` - Git pre-push hook
  - `sec/install_security_hook.sh` - One-click installer
  - `sec/SECURITY_AUDIT_QUICKREF.md` - Quick reference guide
- **Portfolio Cache Improvements**: Enhanced data persistence
  - Increased cache TTL from 5 minutes to 7 days (604,800 seconds)
  - Added "Last updated: X ago" timestamp display in dashboard
  - Native assets cache extended to 7 days
  - Prevents $0.00 display on first page load

### Changed
- **Portfolio Cache Strategy**: Extended cache duration for better UX
  - Portfolio data cached for 7 days instead of 5 minutes
  - Timestamp tracking with user-friendly display
  - Cached data persists across browser sessions

---

## [0.8.0] - 2026-01-26

### Added
- **Comprehensive Security Hardening**: Major security improvements based on OWASP, NIST, and CWE standards
- **Centralized Logging System**: New logging service with web UI
  - In-memory circular buffer (1000 entries) for recent logs
  - SQLite persistence for ERROR and WARNING levels
  - Real-time log streaming via Server-Sent Events (SSE)
  - Automatic sanitization of sensitive data (API keys, wallet addresses, file paths)
  - Log filtering by level and source component
  - Color-coded log entries in web UI at `/logs.html`
- **Enhanced Error Handling**: Protection against information disclosure
  - Generic error messages sent to clients
  - Full error details logged internally with sanitized tracebacks
  - Global exception handlers for consistent error responses
- **Input Validation Framework**: Enhanced validation for all user inputs
  - Request size limits (1MB for file uploads)
  - Wallet address format validation
  - API key format validation
  - Certificate validation before storage
- **CORS Security Hardening**: Microservice security improvements
  - NFT price service: Specific origin whitelist (replaces wildcard)
  - Credential-less CORS for enhanced security
  - Configurable via ALLOWED_ORIGINS environment variable
- **Network Security**: Improved binding configuration
  - Default localhost binding for microservices
  - Warning logs when binding to 0.0.0.0
  - Configurable via BIND_HOST environment variable
- **Security Documentation**:
  - `/SECURITY.md` - Complete security policy and best practices
  - `/sec/ROLLBACK.md` - Detailed rollback procedures for all changes
  - `/docs/MIGRATION_v0.8.md` - Step-by-step upgrade guide
  - `/sec/security_audit_report.md` - Comprehensive security audit findings

### Changed
- **Error Response Format**: All error responses now follow consistent safe format
  - Sensitive information removed from client-facing errors
  - Detailed errors logged server-side only
  - Stack traces sanitized to remove file paths and secrets
- **NFT Price Service CORS**: Restricted to specific origins (security fix)
  - Default: `http://localhost:8000,http://127.0.0.1:8000`
  - Breaking change for custom domains (must configure ALLOWED_ORIGINS)
- **Logging Architecture**: Replaced print statements with centralized logging
  - Consistent log format across all components
  - Log levels: ERROR, WARNING, INFO, DEBUG
  - Automatic log rotation and cleanup

### Security Fixes
- **CRIT-003**: Fixed information disclosure in error messages
  - Stack traces no longer exposed to clients
  - API keys redacted from logs
  - File paths sanitized in error responses
- **CRIT-002**: Fixed wildcard CORS with credentials (NFT microservice)
  - Prevents CSRF attacks via cross-origin requests
  - Restricts access to trusted origins only
- **HIGH-002**: Added request size limits on file uploads
  - Prevents DoS via large file uploads
  - 1MB limit for certificate uploads
  - Memory exhaustion protection
- **HIGH-003**: Fixed network binding exposure
  - Microservices default to localhost only
  - Network access requires explicit configuration
  - Security warnings for public binding
- **MED-004**: Implemented comprehensive audit logging
  - All security-sensitive operations logged
  - Tamper-evident log storage
  - 90-day retention for compliance

### Infrastructure
- New `logs` database table for persistent log storage
- New `/logs/*` API endpoints for log management
- New `/logs.html` frontend page for log viewing
- Global exception handlers in FastAPI application
- Logging service with async operations and sanitization
- Enhanced Docker configurations with security settings

### Documentation
- Security audit report with 24 findings addressed
- Complete rollback procedures for all changes
- Migration guide for v0.7.0 → v0.8.0 upgrade
- Security policy with authentication requirements and best practices
- Environment variable reference for security settings

---

## [0.7.0] - 2026-01-25

### Added
- **New CSS Themes**: Three new visual themes added to the theme selector
  - **Green Terminal**: Classic black background with green text, monospace font (no glow effects)
  - **Ocean Depths**: Deep blue oceanic palette with aqua/teal accents
  - **Sunset Horizon**: Warm orange/purple gradient theme with animated effects
- **API Utilization Tracker**: Monitor API usage and rate limits
  - New collapsible "API Utilization" section on the APIs page
  - Progress bars showing usage percentage with color coding (green/yellow/red)
  - Usage display showing calls made vs limit (e.g., "450 / 50,000")
  - "N/A" shown for APIs without documented daily limits
  - Custom limit setting for any API via modal
  - Auto-refresh every 60 seconds
  - Database tracking of API calls per period
- **Manual Tokens Tab**: Added to the Manage Assets page
  - Track tokens not held in connected wallets
  - Add tokens by ticker or policy ID
  - Edit quantity and labels
  - Separate "Manual Tokens" tab alongside "Wallets" tab
- **Portfolio Data Caching**: Dashboard now shows last cached values on load
  - Portfolio cache persists for 7 days (instead of 5 minutes)
  - "Last updated" timestamp shown below total portfolio value
  - User-friendly time display: "5 minutes ago", "2 hours ago", "3 days ago"
  - No more zeros on page load - cached data displays immediately

### Changed
- **Header Menu Optimization**: Reduced horizontal scrolling with waffle menu
  - New 3x3 grid waffle menu button containing: Manage Assets, APIs, Services, Security
  - Crypto/USD display toggle moved next to "Portfolio Summary" heading (compact style)
  - Header now shows: Privacy Mode, Expand All, Theme selector, Refresh Balances, Waffle Menu
- **Manage Assets Page**: Renamed from "Wallet Manager"
  - Added tabbed interface for Wallets and Manual Tokens
  - Separate header actions per tab
- **Removed Add Wallet/Token section** from main dashboard (now in Manage Assets)

### Security
- **PII Cleanup**: Removed personal identifiable information from repository
  - Replaced real wallet addresses in README examples with fake placeholders
  - Removed default Unraid IP (192.168.x.x) from all scripts
  - Changed sync scripts to use localhost defaults instead of private IPs
  - Sanitized cdp_api_key.json.template (removed PEM markers)

### Infrastructure
- New `api_usage` database table for tracking API call counts
- New `api_rate_limits` database table for custom rate limits
- New utilization endpoints: `GET/PUT/DELETE /settings/api-utilization/*`
- Waffle menu CSS and JavaScript components

---

## [0.6.0] - 2026-01-25

### Added
- **HTTPS/SSL Support**: Optional HTTPS encryption for Docker deployments
  - New nginx-ssl.conf configuration with TLS 1.2/1.3 support
  - Certificate mounting via Docker volume (`./certs:/app/certs:ro`)
  - HTTP to HTTPS redirect when SSL enabled
  - Environment variable `ABCT_SSL_ENABLED=true` to enable
  - Configurable HTTPS port via `ABCT_SSL_PORT` (default: 8443)
- **Security Settings Page**: New `/security.html` page for SSL configuration
  - View current SSL mode and certificate status
  - SSL mode selector (HTTP / HTTPS Self-Signed / HTTPS Custom)
  - Certificate management (generate self-signed, upload custom)
  - Certificate details display (expiry, issuer, SANs)
  - Restart required banner when mode changes
  - Browser warning guide for self-signed certificates
- **Security Router**: New `/security/*` API endpoints
  - `GET /security/settings` - Get current SSL configuration
  - `PUT /security/settings` - Update SSL mode
  - `POST /security/certificate/generate` - Generate self-signed certificate
  - `POST /security/certificate/upload` - Upload custom certificate
  - `GET /security/certificate/info` - Get certificate details
  - `DELETE /security/certificate` - Delete certificate and reset to HTTP
- **SSL Service**: New `ssl_service.py` for certificate management
  - RSA 2048-bit key generation with SHA-256 signatures
  - Subject Alternative Names (SAN) for localhost and 127.0.0.1
  - Certificate validation (expiry, key matching)
  - 365-day default validity for self-signed certs

### Changed
- **run.sh**: Background mode (`-b`) is now the default
  - Use `-f` or `--foreground` to see logs in real-time
  - Added `--https` flag for local HTTPS with auto-generated certificate
  - Added `--cert` and `--key` flags for custom certificates
  - Displays browser warning guidance when using self-signed certs
- Navigation header now includes "Security" link

### Infrastructure
- New `security_settings` database table for SSL configuration
- New `security.py` router with SSL management endpoints
- Docker: nginx-ssl.conf for HTTPS-enabled deployments
- Docker: Exposed port 443 in Dockerfile
- Docker: Certificate volume mount in docker-compose.yml
- Docker: entrypoint.sh handles SSL configuration at startup

---

## [0.5.0] - 2026-01-25

### Added
- **API Management Page**: New `/apis.html` page for managing API keys through the UI
  - Lists all supported APIs grouped by category (Cardano, EVM, Solana, Pricing)
  - Enable/disable APIs with stored keys in database
  - API keys stored in SQLite database, override environment variables
  - Shows FREE or PAID pricing tier for each API
  - Links to API documentation for obtaining keys
  - Status indicators showing configured vs unconfigured APIs
- **Settings Router**: New `/settings/apis` endpoints for API key management
  - `GET /settings/apis` - List all APIs with status
  - `GET /settings/apis/{id}` - Get specific API status
  - `PUT /settings/apis/{id}` - Enable API and save key
  - `DELETE /settings/apis/{id}` - Disable API and remove key
  - `GET /settings/apis/{id}/test` - Test API key validity
- **Wallet Manager Stake Key Grouping**: Cardano wallets grouped by stake key
  - Collapsible sections showing wallet count, total ADA, and token count per stake key
  - Expandable to show individual wallets within each stake group
  - Improved organization for users with multiple addresses under same stake key
- **Bitcoin xpub Support**: Extended public key support for Bitcoin wallets
  - Derives and tracks first 20 addresses from xpub
  - Aggregates balance across all derived addresses

### Fixed
- **Docker Build Failure**: Added `gcc` and `build-essential` to Dockerfile for `bip_utils` compilation
  - Fixed `ed25519-blake2b` wheel build error on fresh Docker builds

### Changed
- Error messages now link to API Management page instead of showing generic warnings
- Navigation links added between Dashboard, Manage Wallets, and Manage APIs pages

### Infrastructure
- New `api_settings` database table for storing API keys and enabled status
- New `settings.py` router with API registry containing metadata for all supported APIs
- Database functions: `get_api_setting()`, `save_api_setting()`, `delete_api_setting()`, `get_api_key()`
- `get_effective_api_key()` helper checks database first, falls back to environment variable

---

## [0.4.0] - 2026-01-25

### Added
- **NFT Image Caching**: Local caching system for NFT images
  - Separate SQLite database (`data/nft_images.db`) to keep binary data isolated
  - Automatic thumbnail generation (150x150 JPEG) for fast loading
  - IPFS gateway support with fallback URLs
  - Cardano CIP-25 metadata extraction via Blockfrost API for image URLs
  - Frontend toggle in NFT section to enable/disable caching (all chains)
  - API endpoints for image retrieval, caching, and management
  - Batch processing with concurrency control
  - Configuration via environment variables or API
- **NFT Wall Gallery**: Visual NFT browser at `/nft-wall.html`
  - Displays all NFTs with cached images in a grid layout
  - Chain tabs to filter by blockchain (Cardano, Ethereum, Solana, Polygon, Base)
  - "All Chains" consolidated view option
  - Click-to-expand modal for full-size images
  - Shows floor prices in native token and USD
  - Cache status tracking with progress indicators
  - "Cache Images" button to download NFT images in batches
  - Accessible via "NFT Wall" button in dashboard NFT section
- **Parallel Wallet Refresh**: Improved performance for wallet sync
  - Wallet balances now refresh in parallel (up to 5 concurrent)
  - Significantly faster sync for multi-wallet portfolios
- **Base Blockchain Support**: Full Base chain wallet and NFT tracking via Alchemy API
  - Native ETH balance tracking on Base
  - ERC-20 token tracking on Base
  - NFT support with intelligent spam filtering
  - Whitelist-based filtering for legitimate NFTs (book.io digital books)
  - Blacklist-based filtering for known scam patterns (airdrops, vouchers, etc.)
- **Polygon Blockchain Support**: Full Polygon chain wallet and NFT tracking via Alchemy API
  - Native POL balance tracking (formerly MATIC)
  - ERC-20 token tracking on Polygon
  - NFT support with spam filtering
- **Etherscan API Integration**: New service supporting multiple EVM chains
  - Transaction history fetching
  - Token transfer history
  - Gas price tracking
  - Works with Etherscan (Ethereum), Basescan (Base), and Polygonscan (Polygon)
- **Solana NFT Support**: NFT tracking for Solana via Helius API
  - Collection metadata and floor prices
  - Spam filtering for common Solana NFT scams
  - Links to Magic Eden marketplace
- **CoinMarketCap Pricing Integration**: Added CMC as fallback pricing source
  - Rich market data: price, 1h/24h change, market cap, 24h volume
  - Supports major coins with POL symbol for Polygon
- **Enhanced Pricing Fallback Chain**: Multiple redundant price sources
  - CoinGecko (primary) → CoinMarketCap → Coinbase → DefiLlama → TapTools
  - DefiLlama now supports all chains via `coingecko:` prefix
  - Coinbase public API as free fallback (no key required)
- **Architecture Documentation**: Added system architecture diagram
  - PDF and PNG formats in `docs/` folder
  - Shows Docker containers, services, routers, and external APIs

### Changed
- **Standardized Wallet File Format**: All wallets now use explicit `chain:address` format
  - Format: `cardano:addr1...`, `bitcoin:bc1...`, `ethereum:0x...`, `base:0x...`, `solana:...`
  - Same 0x address can be tracked on multiple EVM chains (Ethereum, Polygon, Base)
  - Removed auto-detection in favor of explicit chain specification
  - Updated documentation with format examples
- **Multi-Chain NFT Tabs**: Expanded NFT section to support multiple chains
  - Tabs for Cardano, Ethereum, Polygon, Base, and Solana NFTs
  - Chain-specific marketplace links (JPG Store, OpenSea, Magic Eden)
- **Polygon Rebrand**: Updated MATIC to POL throughout the application
  - Display now shows "POL" instead of "MATIC"
  - Updated CoinGecko ID from `matic-network` to `polygon-ecosystem-token`
  - Backend maintains MATIC key for API compatibility

### Fixed
- **MATIC Price $0 Bug**: Fixed Polygon price showing $0 due to CoinGecko ID change
- **TapTools Documentation**: Corrected pricing info (paid tier only, $9/mo+)

### Infrastructure
- New `NFTImageService` class for image caching with Pillow integration
- New `nft_image_database.py` module for image storage
- New `EtherscanService` class with multi-chain support
- New `BaseService` class for Base chain operations
- New `PolygonService` class for Polygon chain operations
- Enhanced Solana service with NFT support
- Enhanced `PricingService` with CMC, Coinbase, and DefiLlama fallbacks
- Database caching for all new chain services
- Parallel wallet refresh with asyncio semaphore for rate limiting

---

## [0.3.0] - 2026-01-25

### Added
- **Ethereum NFT Support**: Full Ethereum NFT tracking via Alchemy API
  - Fetch NFTs for all Ethereum wallets with metadata
  - Floor prices from OpenSea data embedded in Alchemy response
  - Persistent database caching (30-day TTL) to reduce API calls
  - NFT chain tabs to switch between Cardano and Ethereum NFTs
  - Links to OpenSea and Etherscan for each NFT
- **Solana Wallet Support**: Basic SOL balance tracking via Helius API
  - Auto-detection of Solana addresses (base58, 32-44 chars)
  - SOL balance display in portfolio summary
- **Privacy/Blur Mode Enhancement**: Improved blur behavior
  - Only blur numeric values, keeping labels (ADA, BTC, ETH, SOL) visible
  - Added helper functions: `blurValue()`, `formatUSDBlur()`, `formatCryptoBlur()`
  - Applied to all sections: wallets, exchanges, staking, DeFi, governance, NFTs
  - NFT collection names are blurred but total count remains visible
- **NFT Counts in Summary Cards**: Display NFT totals alongside wallet counts
  - Shows "X NFTs" for Cardano and Ethereum in blockchain summary cards
  - Real-time updates when NFT data loads
- **Portfolio History Improvements**:
  - `POST /portfolio/history/backfill` - Backfill historical snapshots with component values
  - Today's value now calculated in real-time when no snapshot exists
  - Chart includes current portfolio value for "today" even before daily snapshot
- **4-Hour Snapshot Updates**: More frequent portfolio snapshots
  - Changed from daily at 12PM CT to every 4 hours
  - Keeps one snapshot per day but updates it throughout the day

### Fixed
- **DRep Governance Display**: Fixed DRep name to show delegated representative name
  - Fetches metadata from IPFS when DRep has registered metadata
  - Displays human-readable name (e.g., "Chris Cata") instead of raw DRep ID
- **NFT Floor Price Loading**: Fixed database floor prices not displaying
  - `load_floor_prices_from_db()` now properly merges DB prices into existing cache
  - Added `_update_nft_collection_data()` to refresh embedded collection data in NFTs
  - Now correctly showing 89+ collections with prices (was showing only 3)
- **Portfolio Chart $0.00 Bug**: Fixed today showing $0.00 in history chart
  - Calculates current portfolio value when snapshot is missing or zero
  - Includes all components: wallets, staking, DeFi, exchanges, NFTs, tracked tokens
- **Ethereum NFT "API Not Configured" Error**: Added ALCHEMY_API_KEY to environment

### Changed
- Portfolio snapshots now update every 4 hours instead of once daily
- Historical chart values now include exchange, NFT, and tracked token components
- NFT section tabs for switching between Cardano and Ethereum NFT views

### Infrastructure
- Added `get_latest_snapshot_time()` database function for 4-hour snapshot logic
- Ethereum NFT service with persistent database caching pattern
- Helius API integration for Solana blockchain support

---

## [0.2.0] - 2026-01-24

### Added
- **Native Assets Consolidation**: Merged "Native Assets (Cardano)" and "Native Tokens" into single unified section
- **Real-time Toggle Updates**: Token toggles now update portfolio totals instantly without page reload
- **Custom Tokens Toggle**: Custom tokens now have include/exclude toggle for portfolio totals
- **Flow Lending (FLOW)**: Added support for FLOW token with liquid staking recognition
- **Midnight (NIGHT)**: Added pricing support for Midnight network token
- **Xerberus (XER)**: Added XER token to pricing service
- **Iagon (IAG) Staking**: Track staked IAG positions via transaction history analysis
- **TapTools Balance Verification**: New service to cross-check wallet balances against TapTools API
  - `GET /portfolio/verify/{address}` - Compare single wallet with TapTools data
  - `GET /portfolio/taptools/summary` - Full portfolio comparison grouped by stake key
  - Identifies discrepancies from DeFi positions, stake key aggregation, or missing UTXOs
- **Stake Key Discovery**: Auto-discover all addresses under a stake key
  - `GET /portfolio/stake/discover/{address}` - Find all addresses sharing the stake key
  - `POST /portfolio/stake/sync` - Add missing addresses to tracking
  - Shows tracked vs missing addresses with ADA balances
- **DeFi Analysis**: Deep analysis of locked ADA and DeFi positions
  - `GET /portfolio/defi/analysis/{address}` - Investigate DeFi-locked ADA
  - Detects staking positions across Indigo, Strike, Liqwid, Iagon
  - Compares local balance with TapTools including staking rewards

### Fixed
- **AGIX Token**: Corrected policy ID to SingularityNET contract with 8 decimals
- **Toggle Race Conditions**: Prevented concurrent toggle operations causing state reversion
- **Custom Tokens NoneType Error**: Fixed ticker lookup when ticker is None vs empty string
- **NIGHT Decimals**: Native NIGHT token now displays correctly with 6 decimals

### Changed
- Native tokens section moved to bottom half of page
- Collapsible sections for Native Assets and Custom Tokens
- Improved token display with section headers ("Tokens with Value" / "Other Tokens")

---

## [0.1.0] - 2026-01-23

### Added
- Initial release of ABCT Portfolio Tracker
- **Multi-chain Support**: Cardano, Bitcoin, Ethereum wallet tracking
- **Exchange Integration**: Coinbase portfolio sync via CDP API
- **DeFi Tracking**:
  - Indigo Protocol (INDY staking, iAssets)
  - Liqwid Finance (LQ staking)
  - Strike Finance (STRIKE staking)
  - Minswap, SundaeSwap, WingRiders LP tokens
- **Staking Rewards**: ADA delegation rewards tracking via CExplorer
- **NFT Support**: Cardano NFT tracking with floor prices via TapTools
- **Native Assets**: Track all Cardano native tokens with pricing
- **Custom Tokens**: Manually add tokens not auto-detected
- **Portfolio History**: 7-day value chart with daily snapshots
- **Price Service**: CoinGecko integration with TapTools/DefiLlama fallback

### Infrastructure
- FastAPI backend with async SQLite database
- Vanilla HTML/CSS/JS frontend (no build required)
- Local-first architecture - all data stays on your machine
- Cross-platform support (macOS, Linux, Windows WSL)

---

## Version History Summary

| Version | Date | Description |
|---------|------|-------------|
| 0.6.0 | 2026-01-25 | HTTPS/SSL support, Security Settings page, run.sh improvements |
| 0.5.0 | 2026-01-25 | API Management page, stake key wallet grouping, Bitcoin xpub support |
| 0.4.0 | 2026-01-25 | Base/Polygon support, CMC pricing, Etherscan API, POL rebrand, architecture docs |
| 0.3.0 | 2026-01-25 | Ethereum NFTs, Solana support, privacy mode improvements, chart fixes |
| 0.2.0 | 2026-01-24 | Native assets consolidation, real-time toggles, new tokens |
| 0.1.0 | 2026-01-23 | Initial release |

---

## Upgrade Notes

### Upgrading to 0.6.0
No database migrations required. The new `security_settings` table is created automatically on first run.

**New Features:**
- Navigate to `/security.html` or click "Security" from the dashboard to configure SSL
- For local development, continue using HTTP (no changes needed)
- For Docker deployments with HTTPS, see below

**Enabling HTTPS in Docker:**
Certificates are auto-generated on container startup if not provided:
```bash
# Just add one line to .env:
echo "ABCT_SSL_ENABLED=true" >> .env

# Restart container:
docker-compose down && docker-compose up -d

# Access at https://localhost:8443
```

**Using custom certificates (optional):**
```bash
mkdir -p certs
cp your-cert.crt certs/server.crt
cp your-key.key certs/server.key
# Then enable SSL and restart as above
```

**run.sh Changes:**
- Background mode is now the default (no `-b` flag needed)
- Use `-f` or `--foreground` to see logs in terminal
- Use `--https` to run with auto-generated self-signed certificate locally

**Breaking Changes:** None. Existing HTTP functionality preserved.

---

### Upgrading to 0.5.0
No database migrations required. The new `api_settings` table is created automatically on first run.

**New Features:**
- Navigate to `/apis.html` or click "Manage APIs" from the dashboard to configure API keys
- API keys saved through the UI are stored in the database and override environment variables
- Cardano wallets in the Wallet Manager are now grouped by stake key for easier organization

**Breaking Changes:** None. Existing functionality preserved. Environment variable API keys continue to work.

---

### Upgrading to 0.4.0
No database migrations required. New API keys enable additional features:

**Environment Variables** (add to `.env`):
```bash
# Etherscan API (optional - for transaction history on Ethereum/Base/Polygon)
ETHERSCAN_API_KEY=your_etherscan_api_key

# CoinMarketCap API (optional - fallback pricing source)
CMC_API_KEY=your_coinmarketcap_api_key
```

**Wallet File Format Change:**
Update your `data/wallets.txt` to use the new standardized format:
```
# Old format (auto-detect) - no longer recommended
addr1q82aa2gjsd...
0xcb11eede3d71...

# New format (explicit chain prefix) - required
cardano:addr1q82aa2gjsd...
ethereum:0xcb11eede3d71...
base:0xba40f354b775...
```

**Multi-Chain EVM Wallets:**
The same 0x address can now be tracked on multiple EVM chains by adding separate entries:
```
ethereum:0x0000000000000000000000000000000000000000
polygon:0x0000000000000000000000000000000000000000
base:0x0000000000000000000000000000000000000000
```

**After Upgrade:**
1. Update `data/wallets.txt` to use explicit chain prefixes
2. Restart the server: `./run.sh`
3. Refresh wallets to fetch data for new chains

**Breaking Changes:** Auto-detection of wallet chains is deprecated. Wallets should use explicit `chain:address` format.

---

### Upgrading to 0.3.0
No database migrations required. New API keys are needed for full functionality:

**Environment Variables** (add to `.env`):
```bash
# Ethereum NFTs (required for Ethereum NFT support)
ALCHEMY_API_KEY=your_alchemy_api_key

# Solana (required for Solana wallet support)
HELIUS_API_KEY=your_helius_api_key
```

**After Upgrade:**
1. Restart the server: `./run.sh`
2. Backfill historical chart data (optional but recommended):
   ```bash
   curl -X POST http://127.0.0.1:8000/portfolio/history/backfill
   ```
   This updates historical snapshots to include NFT, exchange, and tracked token values.

**Breaking Changes:** None. Existing functionality preserved.

---

### Upgrading to 0.2.0
No database migrations required. New features are automatically available after updating code and restarting the server.

```bash
./stop.sh
# Update code (git pull or copy files)
./run.sh
```

Token tracking preferences are preserved. New tokens (FLOW, NIGHT, XER) will appear in Native Assets section and can be toggled for portfolio inclusion.
