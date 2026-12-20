"""
DeFi Protocol Tracking for Cardano

Identifies DeFi protocol tokens, LP positions, and staking receipts.
Tracks staked positions, pending rewards, and APY/APR via protocol APIs.
"""

import asyncio
import httpx
import bech32
import traceback
from typing import Optional, List, Dict
from datetime import datetime, timedelta
import logging

import sys
from database import connect_db
sys.path.insert(0, str(__file__).rsplit('/', 2)[0])
from config import BLOCKFROST_BASE_URL
from services.http_client import (
    get_client,
    blockfrost_fetch,
    record_iagon_auth_error,
    is_iagon_auth_in_cooldown,
)
from services.api_key_manager import APIKeyManager

# Shared Blockfrost key resolver: DB-stored key (Settings page) first, env
# var fallback — same precedence/caching as engine/indexing/cardano_indexer.py
# and friends. Resolved per-request (subject to the manager's own TTL cache),
# never read once at import time, so a key saved via Settings takes effect
# without a restart. See ABCT-BF-KEY-UNIFY-2026-09-27.
_blockfrost_keys = APIKeyManager("blockfrost", "BLOCKFROST_API_KEY")

# Protocol API endpoints
INDIGO_API_BASE = "https://analytics.indigoprotocol.io"
KOIOS_API_BASE = "https://api.koios.rest/api/v1"
LIQWID_REWARDS_API = "https://api.sundae-rewards.sundaeswap.finance/api/v1/liqwid"
SURF_LENDING_API = "https://api.surflending.org"
STRIKE_V2_API_BASE = "https://api.strikefinance.org"

# Strike Finance staking contract
STRIKE_STAKING_ADDRESS = "addr1z9yh4zcqs4gh78ysvh8nqp40fsnxg49nn3h6x25az9k8tms6409492020k6xml8uvwn34wrexagjh5fsk5xk96jyxk2qf3a7kj"
STRIKE_STAKING_NFT_POLICY = "497a8b0085517f1c9065cf3006af4c266454b39c6fa32a9d116c75ee"
STRIKE_TOKEN_POLICY = "f13ac4d66b3ee19a6aa0f2a22298737bd907cc95121662fc971b5275"
STRIKE_REWARDS_ADDRESS = "addr1z9yh4zcqs4gh78ysvh8nqp40fsnxg49nn3h6x25az9k8tms6409492020k6xml8uvwn34wrexagjh5fsk5xk96jyxk2qf3a7kj"

# Liqwid Finance staking contract
# NOTE: the Blockfrost contract scan against LIQWID_STAKING_ADDRESS is retired —
# Agora stakes are queried via the official GraphQL API by payment credential.
LIQWID_STAKING_ADDRESS = "addr1w8arvq7j9qlrmt0wpdvpp7h4jr4fmfk8l653p9t907v2nsss7w7r4"
LIQWID_LQ_TOKEN = "da8c30857834c6ae7203935b89278c532b3995245295456f993e1d244c51"
LIQWID_GRAPHQL_API = "https://v2.api.liqwid.finance/graphql"

# Flow Lending - liquid staking (tokens stay in wallet)
FLOW_TOKEN_POLICY = "2d9db8a89f074aa045eab177f23a3395f62ced8b53499a9e4ad46c80"
FLOW_ASSET = "2d9db8a89f074aa045eab177f23a3395f62ced8b53499a9e4ad46c80464c4f57"

# Iagon staking contracts (addresses from DefiLlama adapter maintained by Iagon)
# NOTE: Old staking contract excluded — it's deprecated and shows ~7568 IAG that was refunded
# separately. Including it would double-count staked IAG.
IAGON_OLD_STAKING_ADDRESS = "addr1w9k25wa83tyfk5d26tgx4w99e5yhxd86hg33yl7x7ej7yusggvmu3"  # DEPRECATED
IAGON_OPERATOR_STAKING_ADDRESS = "addr1zxkrtm5fcf43ukp8w8kstt65kelawutmht4a0aezl06rp43y2c4s7gthspjk2c4557c9zltqcssl4qz7x5syzf7yknhqma7zxx"
IAGON_DELEGATED_STAKING_ADDRESS = "addr1z8awewqwaek2m7w6c5vyycldf5tykw87w820da273a4smgpy2c4s7gthspjk2c4557c9zltqcssl4qz7x5syzf7yknhq6uv6j0"
IAGON_BATCHER_ADDRESS = "addr1v8ckrqqrj4u34sxt45vdu8s8nqq3lm3lc8s7su5nyzaq9tcqy2n8j"  # Active batcher/aggregator
IAGON_ALL_STAKING_ADDRESSES = {
    IAGON_OPERATOR_STAKING_ADDRESS,
    IAGON_DELEGATED_STAKING_ADDRESS, IAGON_BATCHER_ADDRESS
}
# Staking-only addresses (excluding batcher and deprecated old contract)
# The batcher is transient; only actual staking contract outputs reflect current stake
IAGON_STAKING_CONTRACT_ADDRESSES = {
    IAGON_OPERATOR_STAKING_ADDRESS,
    IAGON_DELEGATED_STAKING_ADDRESS
}
IAGON_IAG_POLICY = "5d16cc1a177b5d9ba9cfa9793b07e60f1fb70fea1f8aef064415d114"
IAGON_IAG_ASSET = "5d16cc1a177b5d9ba9cfa9793b07e60f1fb70fea1f8aef064415d114494147"

# Global semaphore to limit concurrent Iagon scans (each scan makes many Blockfrost calls).
# Without this, 44+ wallets scanning simultaneously overwhelms Blockfrost rate limits.
_iagon_scan_semaphore = asyncio.Semaphore(3)

logger = logging.getLogger(__name__)

# Known DeFi Protocol Policy IDs and Token Information
DEFI_PROTOCOLS = {
    # === Indigo Protocol ===
    "533bb94a8850ee3ccbe483106489399112b74c905342cb1792a797a0": {
        "protocol": "Indigo",
        "token": "INDY",
        "type": "governance",
        "decimals": 6,
        "description": "Indigo governance token"
    },
    "f66d78b4a3cb3d37afa0ec36461e51ecbde00f26c8f0a68f94b69880": {
        "protocol": "Indigo",
        "token": "iAsset",
        "type": "synthetic",
        "decimals": 6,
        "description": "Indigo synthetic assets (iUSD, iBTC, iETH)"
    },

    # === Liqwid Finance ===
    "da8c30857834c6ae7203935b89278c532b3995245295456f993e1d24": {
        "protocol": "Liqwid",
        "token": "LQ",
        "type": "governance",
        "decimals": 6,
        "description": "Liqwid governance token"
    },
    "d195ca7b121c6a0689e84cf3d6d526f1813e53266661c55a91027bdd": {
        "protocol": "Liqwid",
        "token": "qToken",
        "type": "receipt",
        "decimals": 6,
        "description": "Liqwid supply receipt tokens"
    },

    # === Minswap ===
    "29d222ce763455e3d7a09a665ce554f00ac89d2e99a1a83d267170c6": {
        "protocol": "Minswap",
        "token": "MIN",
        "type": "governance",
        "decimals": 6,
        "description": "Minswap governance token"
    },
    "0be55d262b29f564998ff81efe21bdc0022621c12f15af08d0f2ddb1": {
        "protocol": "Minswap",
        "token": "LP",
        "type": "lp",
        "decimals": 0,
        "description": "Minswap liquidity pool tokens"
    },
    "e4214b7cce62ac6fbba385d164df48e157eae5863521b4b67ca71d86": {
        "protocol": "Minswap",
        "token": "Farm",
        "type": "staking_receipt",
        "decimals": 0,
        "description": "Minswap yield farming receipts"
    },

    # === SundaeSwap ===
    "9a9693a9a37912a5097918f97918d15240c92ab729a0b7c4aa144d77": {
        "protocol": "SundaeSwap",
        "token": "SUNDAE",
        "type": "governance",
        "decimals": 6,
        "description": "SundaeSwap governance token"
    },
    "0029cb7c88c7567b63d1a512c0ed626aa169688ec980730c0473b913": {
        "protocol": "SundaeSwap",
        "token": "LP",
        "type": "lp",
        "decimals": 0,
        "description": "SundaeSwap liquidity pool tokens"
    },

    # === Strike Finance ===
    # STRIKE in the wallet is auto-eligible for Strike's liquid revenue-share
    # staking (no lockup, daily snapshots, 15-day distribution cycle), so
    # we classify it as liquid_staking rather than passive governance.
    "f13ac4d66b3ee19a6aa0f2a22298737bd907cc95121662fc971b5275": {
        "protocol": "Strike",
        "token": "STRIKE",
        "type": "liquid_staking",
        "decimals": 6,
        "description": "Strike Finance — liquid staking (revenue share)"
    },

    # === WingRiders ===
    "c0ee29a85b13209423b10447d3c2e6a50641a15c57770e27cb9d5073": {
        "protocol": "WingRiders",
        "token": "WRT",
        "type": "governance",
        "decimals": 6,
        "description": "WingRiders governance token"
    },
    "026a18d04a0c642759bb3d83b12e3344894e5c1c7b2aeb1a2113a570": {
        "protocol": "WingRiders",
        "token": "LP",
        "type": "lp",
        "decimals": 0,
        "description": "WingRiders liquidity pool tokens"
    },

    # === DJED Stablecoin ===
    "8db269c3ec630e06ae29f74bc39edd1f87c819f1056206e879a1cd61": {
        "protocol": "DJED",
        "token": "DJED",
        "type": "stablecoin",
        "decimals": 6,
        "description": "DJED algorithmic stablecoin"
    },
    "884892bcdc360bcef87d6b3f806e7f9cd5ac30d999d49970e7a903ae": {
        "protocol": "DJED",
        "token": "SHEN",
        "type": "reserve",
        "decimals": 6,
        "description": "SHEN reserve token"
    },

    # === Lenfi (formerly Aada) ===
    "8fef2d34078659493ce161a6c7fba4b56afefa8535296a5743f69587": {
        "protocol": "Lenfi",
        "token": "LENFI",
        "type": "governance",
        "decimals": 6,
        "description": "Lenfi governance token"
    },

    # === Optim Finance ===
    "e52964af4fffdb54504859875b1827b60ba679074996571f26b8ca14": {
        "protocol": "Optim",
        "token": "OADA",
        "type": "liquid_staking",
        "decimals": 6,
        "description": "Optim liquid staked ADA"
    },

    # === Splash (ex-Spectrum DEX) ===
    "7aca4c98b65906a5d8e3dfa174dcaa72d190e0eae5ee279df6b87c5a": {
        "protocol": "Splash",
        "token": "LP",
        "type": "lp",
        "decimals": 0,
        "description": "Splash liquidity pool tokens"
    },

    # === MuesliSwap ===
    "af3d70acf4bd5b3abb319a7d75c89fb3e56eafcdd46b2e9b57a2999f": {
        "protocol": "MuesliSwap",
        "token": "LP",
        "type": "lp",
        "decimals": 0,
        "description": "MuesliSwap liquidity pool tokens"
    },

    # === Spectrum Finance (DEFUNCT - protocol shut down Sept 2025, SPF airdrop refund completed) ===
    "6c8642400e8437f737eb86df0fc8a8437c760f48592b1ba8f5767e81": {
        "protocol": "Spectrum",
        "token": "SPF",
        "type": "reserve",
        "decimals": 6,
        "description": "Spectrum Finance token (protocol discontinued)"
    },

    # === Flow Lending ===
    "2d9db8a89f074aa045eab177f23a3395f62ced8b53499a9e4ad46c80": {
        "protocol": "Flow Lending",
        "token": "FLOW",
        "type": "liquid_staking",
        "decimals": 6,
        "description": "Flow Lending - tokens stay in wallet (liquid staking)"
    },

    # === VyFinance ===
    "804f5544c1962a40546827cab750a88404dc7108c0f588b72c2e2c91": {
        "protocol": "VyFinance",
        "token": "VYFI",
        "type": "governance",
        "decimals": 6,
        "description": "VyFinance governance token"
    },

    # === Stablecoins ===
    "25c5de5f5b286073c593edfd77b48abc7a48e5a4f3d4cd9d428ff935": {
        "protocol": "Wanchain",
        "token": "USDC",
        "type": "stablecoin",
        "decimals": 6,
        "description": "Bridged USDC"
    },
    "25c5de5f5b286073c593edfd77b48abc7a48e5a4f3d4cd9d428ff93555534454": {
        "protocol": "Wanchain",
        "token": "USDT",
        "type": "stablecoin",
        "decimals": 6,
        "description": "Bridged USDT"
    },
    "25c5de5f5b286073c593edfd77b48abc7a48e5a4f3d4cd9d428ff935444149": {
        "protocol": "Wanchain",
        "token": "DAI",
        "type": "stablecoin",
        "decimals": 6,
        "description": "Bridged DAI"
    },

    # === FluidTokens (CIP-68 token) ===
    "577f0b1342f8f8f4aed3388b80a8535812950c7a892495c0ecdf0f1e": {
        "protocol": "FluidTokens",
        "token": "FLDT",
        "type": "governance",
        "decimals": 6,
        "description": "FluidTokens governance token (FluidDAO)"
    },

    # === Iagon (DePIN - utility token, NOT governance) ===
    "5d16cc1a177b5d9ba9cfa9793b07e60f1fb70fea1f8aef064415d114": {
        "protocol": "Iagon",
        "token": "IAG",
        "type": "depin",
        "decimals": 6,
        "description": "Iagon DePIN utility token"
    },

    # === SingularityNET ===
    "f43a62fdc3965df486de8a0d32fe800963589c41b38946602a0dc535": {
        "protocol": "SingularityNET",
        "token": "AGIX",
        "type": "governance",
        "decimals": 8,
        "description": "SingularityNET AI token"
    },

    # === Xerberus ===
    "6d06570ddd778ec7c0cca09d381eca194e90c8cffa7582879735dbde": {
        "protocol": "Xerberus",
        "token": "XER",
        "type": "governance",
        "decimals": 6,
        "description": "Xerberus risk management token"
    },
}

def _price_usd_of(prices: Dict, symbol: str) -> float:
    """USD price for a token symbol from the tracked-prices map, else 0."""
    data = prices.get((symbol or '').upper(), {})
    return data.get('usd', 0) if isinstance(data, dict) else 0


def iter_staking_token_values(protocol_data: Dict, prices: Dict) -> List[Dict]:
    """
    Canonical valuation of ONE protocol's cached staking entry.

    Yields one entry per position across EVERY kind the aggregator produces —
    staked token arrays, Strike V2 trading balance and vault deposits, Indigo
    CDPs and stability-pool deposits, plus pending rewards. All USD totals
    shown anywhere (staking tab, dashboard top holdings, token detail, net
    worth snapshots) must be derived from these entries so the screens agree
    by construction.

    Entry: {kind, token, amount, usd, priced, raw}
      - kind: staked|trading_balance|vault|cdp|stability_pool|reward
      - priced=False means the USD value could not be computed from real
        prices; usd is 0 then (the amount stays visible — flag, don't hide).
      - CDP usd is NET equity: collateral valued in ADA minus minted iAsset
        debt at current prices (gross figures remain on the raw position).
    """
    entries = []
    ada_price = _price_usd_of(prices, 'ADA')

    for stake in (protocol_data.get('staked') or []):
        try:
            token = (stake.get('token') or 'ADA').upper()
            amount = float(stake.get('amount') or 0)
        except (TypeError, ValueError):
            continue
        if amount <= 0:
            continue
        price = _price_usd_of(prices, token)
        entries.append({
            'kind': 'staked', 'token': token, 'amount': amount,
            'usd': amount * price, 'priced': price > 0, 'raw': stake,
        })

    try:
        v2_balance = float(protocol_data.get('v2_balance') or 0)
    except (TypeError, ValueError):
        v2_balance = 0.0
    if v2_balance > 0:
        entries.append({
            'kind': 'trading_balance', 'token': 'ADA', 'amount': v2_balance,
            'usd': v2_balance * ada_price, 'priced': ada_price > 0, 'raw': None,
        })

    for vault in (protocol_data.get('v2_vault_positions') or []):
        try:
            value_ada = float(vault.get('value_ada') or 0)
        except (TypeError, ValueError):
            continue
        if value_ada <= 0:
            continue
        # A share_price fallback means value_ada is a floor, not a market
        # valuation — flag it and keep it out of USD totals
        priced = bool(vault.get('priced', True)) and ada_price > 0
        entries.append({
            'kind': 'vault', 'token': 'ADA', 'amount': value_ada,
            'usd': value_ada * ada_price if priced else 0.0,
            'priced': priced, 'raw': vault,
        })

    for cdp in (protocol_data.get('cdps') or []):
        try:
            collateral_ada = float(cdp.get('collateral_ada') or 0)
            minted_amount = float(cdp.get('minted_amount') or 0)
        except (TypeError, ValueError):
            continue
        if collateral_ada <= 0 and minted_amount <= 0:
            continue
        minted_asset = (cdp.get('asset') or 'iUSD')
        minted_price = _price_usd_of(prices, minted_asset)
        # Net equity requires BOTH sides priced (debt with an unknown price
        # would silently overstate equity)
        priced = ada_price > 0 and (minted_amount <= 0 or minted_price > 0)
        net_usd = collateral_ada * ada_price - minted_amount * minted_price
        entries.append({
            'kind': 'cdp', 'token': 'ADA', 'amount': collateral_ada,
            'usd': net_usd if priced else 0.0, 'priced': priced, 'raw': cdp,
        })

    for sp in (protocol_data.get('stability_pool') or []):
        try:
            deposited = float(sp.get('deposited') or 0)
        except (TypeError, ValueError):
            continue
        if deposited <= 0:
            continue
        asset = (sp.get('asset') or 'iUSD')
        price = _price_usd_of(prices, asset)
        entries.append({
            'kind': 'stability_pool', 'token': asset.upper(), 'amount': deposited,
            'usd': deposited * price, 'priced': price > 0, 'raw': sp,
        })

    reward_token = protocol_data.get('reward_token')
    try:
        pending = float(protocol_data.get('pending_rewards') or 0)
    except (TypeError, ValueError):
        pending = 0.0
    if reward_token and pending > 0:
        rt = reward_token.upper()
        price = _price_usd_of(prices, rt)
        entries.append({
            'kind': 'reward', 'token': rt, 'amount': pending,
            'usd': pending * price, 'priced': price > 0, 'raw': None,
        })

    return entries


def staking_portfolio_rows(
    user_id: int,
    protocols: Dict,
    prices: Dict,
    *,
    include_rewards: bool = True,
) -> List[Dict]:
    """
    portfolio_positions rows for a cached staking payload, derived from
    iter_staking_token_values so /portfolio/instant agrees with every other
    money surface.

    quantity is the REAL position amount; last_price_usd is the effective
    unit value (entry.usd / amount), so quantity x price == the shared
    valuation exactly — CDPs land at NET equity, unpriced entries at 0.
    source_detail is kind-suffixed for non-staked kinds so upsert keys
    (user_id, symbol, source_type, source_detail) never collide across kinds.

    source_detail is ALWAYS the lower-cased protocol id — one canonical
    form, deliberately NOT configurable: writers emitting different casings
    made the same position land under two upsert keys ('Indigo' vs
    'indigo'), doubling /portfolio/instant (2026-07-12 rollback, D1).
    include_rewards preserves each caller's pre-existing rewards-inclusion
    semantics.
    """
    rows = []
    for protocol_name, protocol_data in (protocols or {}).items():
        detail_base = protocol_name.lower()
        for entry in iter_staking_token_values(protocol_data, prices):
            if entry['amount'] <= 0:
                continue
            if entry['kind'] == 'reward':
                if not include_rewards:
                    continue
                detail = f"{detail_base}_rewards"
            elif entry['kind'] == 'staked':
                detail = detail_base
            else:
                detail = f"{detail_base}_{entry['kind']}"
            rows.append({
                'user_id': user_id,
                'symbol': entry['token'],
                'quantity': entry['amount'],
                'source_type': 'staking',
                'source_detail': detail,
                'chain': 'cardano',
                'last_price_usd': (
                    entry['usd'] / entry['amount'] if entry['amount'] > 0 else 0
                ),
            })
    return rows


# Token type categories for display
TOKEN_CATEGORIES = {
    "governance": "Governance Tokens",
    "lp": "Liquidity Pool Tokens",
    "staking_receipt": "Staking Receipts",
    "receipt": "Protocol Receipts",
    "synthetic": "Synthetic Assets",
    "stablecoin": "Stablecoins",
    "reserve": "Reserve Tokens",
    "liquid_staking": "Liquid Staking",
    "depin": "DePIN Tokens",
}


class DeFiService:
    """Service for tracking Cardano DeFi positions."""

    def __init__(self):
        pass

    async def _get_headers(self) -> dict:
        """
        Get Blockfrost headers with the key resolved from DB (Settings page)
        first, env var fallback — via the shared APIKeyManager so this stays
        in lockstep with every other Blockfrost caller in the app.
        """
        key = await _blockfrost_keys.get_api_key()
        return {"project_id": key} if key else {}

    async def analyze_wallet_defi(self, address: str) -> Optional[Dict]:
        """
        Analyze a wallet's DeFi positions.

        Returns categorized DeFi holdings including:
        - Protocol tokens (governance, LP, receipts)
        - Stablecoins
        - Summary by protocol
        """
        try:
            # Get all UTXOs
            hdrs = await self._get_headers()
            if is_iagon_auth_in_cooldown(hdrs):
                return None
            logger.info(f"[DeFi] Fetching UTXOs for {address[:20]}... API key present: {bool(hdrs.get('project_id'))}")
            response = await blockfrost_fetch(
                f"/addresses/{address}/utxos",
                headers=hdrs,
                timeout=30.0
            )

            if response.status_code in (402, 403):
                if record_iagon_auth_error(response.status_code, hdrs):
                    logger.warning(
                        f"[DeFi] Iagon Insight returned HTTP {response.status_code} ({response.text[:160]}) — "
                        "configure your Iagon Insight key in Settings -> APIs -> Iagon Insight or set IAGON_API_KEY. "
                        "Suppressing repeated auth errors for 60s."
                    )
                return None

            if response.status_code != 200:
                logger.error(f"[DeFi] Failed to get UTXOs for {address[:20]}...: HTTP {response.status_code} - {response.text[:200]}")
                return None

            utxos = response.json()
            logger.info(f"[DeFi] Got {len(utxos)} UTXOs for {address[:20]}...")

            # Analyze assets
            defi_positions = {}
            protocol_summary = {}

            for utxo in utxos:
                for amount in utxo.get('amount', []):
                    unit = amount['unit']
                    quantity = int(amount['quantity'])

                    if unit == 'lovelace':
                        continue

                    policy_id = unit[:56]
                    asset_name_hex = unit[56:]

                    # Decode asset name
                    try:
                        asset_name = bytes.fromhex(asset_name_hex).decode('utf-8') if asset_name_hex else ""
                    except Exception:
                        asset_name = asset_name_hex

                    # Check if it's a known DeFi token
                    if policy_id in DEFI_PROTOCOLS:
                        info = DEFI_PROTOCOLS[policy_id]
                        protocol = info['protocol']
                        token = info['token']
                        token_type = info['type']
                        decimals = info['decimals']

                        # Create unique key
                        key = f"{protocol}:{token}"
                        if asset_name and token in ['LP', 'qToken', 'iAsset']:
                            key = f"{protocol}:{token}:{asset_name}"

                        if key not in defi_positions:
                            defi_positions[key] = {
                                'protocol': protocol,
                                'token': token,
                                'asset_name': asset_name or token,
                                'type': token_type,
                                'type_label': TOKEN_CATEGORIES.get(token_type, token_type),
                                'quantity_raw': 0,
                                'decimals': decimals,
                                'description': info['description'],
                                'policy_id': policy_id
                            }

                        defi_positions[key]['quantity_raw'] += quantity

                        # Update protocol summary
                        if protocol not in protocol_summary:
                            protocol_summary[protocol] = {
                                'protocol': protocol,
                                'tokens': [],
                                'has_governance': False,
                                'has_lp': False,
                                'has_staking': False
                            }

                        if token_type == 'governance':
                            protocol_summary[protocol]['has_governance'] = True
                        elif token_type == 'lp':
                            protocol_summary[protocol]['has_lp'] = True
                        elif token_type in ['staking_receipt', 'receipt']:
                            protocol_summary[protocol]['has_staking'] = True

            # Calculate formatted quantities
            for key, pos in defi_positions.items():
                pos['quantity'] = pos['quantity_raw'] / (10 ** pos['decimals'])
                pos['quantity_formatted'] = f"{pos['quantity']:,.6f}".rstrip('0').rstrip('.')

                # Add to protocol summary
                protocol = pos['protocol']
                if protocol in protocol_summary:
                    protocol_summary[protocol]['tokens'].append({
                        'token': pos['asset_name'],
                        'type': pos['type_label'],
                        'quantity': pos['quantity_formatted']
                    })

            # Resolve LP position values via pool reserves + TapTools pricing
            lp_positions = {k: v for k, v in defi_positions.items() if v['type'] == 'lp'}
            if lp_positions:
                from services.defi_protocols.cardano.utils import resolve_lp_value
                lp_tasks = {}
                for key, pos in lp_positions.items():
                    unit = pos['policy_id'] + (
                        bytes(pos['asset_name'], 'utf-8').hex()
                        if pos['asset_name'] != pos['token'] else ''
                    )
                    lp_tasks[key] = resolve_lp_value(
                        unit, pos['quantity_raw'], pos['protocol']
                    )

                lp_results = await asyncio.gather(
                    *lp_tasks.values(), return_exceptions=True
                )
                for lp_key, lp_val in zip(lp_tasks.keys(), lp_results):
                    if isinstance(lp_val, dict) and lp_val:
                        defi_positions[lp_key]['value_usd'] = lp_val['value_usd']
                        defi_positions[lp_key]['value_ada'] = lp_val.get('value_ada', 0)
                        defi_positions[lp_key]['pair_name'] = lp_val.get('pair_name', '')
                        defi_positions[lp_key]['pool_share_pct'] = lp_val.get('pool_share_pct', 0)
                        defi_positions[lp_key]['underlying_tokens'] = [
                            {
                                'symbol': lp_val['token_a']['symbol'],
                                'amount': lp_val['token_a']['amount'],
                                'value_usd': lp_val['token_a']['value_usd'],
                            },
                            {
                                'symbol': lp_val['token_b']['symbol'],
                                'amount': lp_val['token_b']['amount'],
                                'value_usd': lp_val['token_b']['value_usd'],
                            },
                        ]
                        # Update display name to pair
                        if lp_val.get('pair_name'):
                            defi_positions[lp_key]['asset_name'] = lp_val['pair_name']
                        logger.info(
                            f"[DeFi] LP valued: {lp_val.get('pair_name', lp_key)} = "
                            f"${lp_val['value_usd']:.2f}"
                        )

            # Fetch logo URLs for governance tokens
            gov_tokens = [pos['token'] for pos in defi_positions.values() if pos['type'] == 'governance']
            if gov_tokens:
                logo_coros = {t: self._get_token_logo_url(t) for t in set(gov_tokens)}
                logo_results = await asyncio.gather(*logo_coros.values(), return_exceptions=True)
                logo_map = {}
                for t, result in zip(logo_coros.keys(), logo_results):
                    if isinstance(result, str):
                        logo_map[t] = result
                for pos in defi_positions.values():
                    if pos['type'] == 'governance' and pos['token'] in logo_map:
                        pos['logo_url'] = logo_map[pos['token']]

            # Categorize by type
            by_category = {}
            for key, pos in defi_positions.items():
                cat = pos['type_label']
                if cat not in by_category:
                    by_category[cat] = []
                by_category[cat].append(pos)

            logger.info(f"[DeFi] Found {len(defi_positions)} DeFi positions in {address[:20]}... Categories: {list(by_category.keys())}")

            return {
                'address': address,
                'defi_positions': list(defi_positions.values()),
                'by_category': by_category,
                'protocol_summary': list(protocol_summary.values()),
                'total_protocols': len(protocol_summary),
                'total_positions': len(defi_positions)
            }

        except Exception as e:
            logger.error(f"[DeFi] Error analyzing DeFi for {address[:20]}...: {e}\n{traceback.format_exc()}")
            return None

    async def get_protocol_info(self, protocol_name: str) -> Dict:
        """Get information about a specific DeFi protocol."""
        protocol_tokens = []

        for policy_id, info in DEFI_PROTOCOLS.items():
            if info['protocol'].lower() == protocol_name.lower():
                protocol_tokens.append({
                    'token': info['token'],
                    'type': info['type'],
                    'decimals': info['decimals'],
                    'description': info['description'],
                    'policy_id': policy_id
                })

        return {
            'protocol': protocol_name,
            'tokens': protocol_tokens
        }

    def get_supported_protocols(self) -> List[str]:
        """Get list of supported DeFi protocols."""
        protocols = set()
        for info in DEFI_PROTOCOLS.values():
            protocols.add(info['protocol'])
        return sorted(list(protocols))

    async def get_indigo_staking(self, address: str, payment_creds: Optional[List[str]] = None) -> Optional[Dict]:
        """
        Get Indigo Protocol staking positions for an address.
        Uses Indigo Analytics API to find staked INDY.

        payment_creds: optional stake-account-wide credential set to match
        owners against (falls back to the address's own credential).
        """
        try:
            creds = self._resolve_cred_set(address, payment_creds)
            if not creds:
                return None

            client = get_client("blockfrost", timeout=15.0)

            # Fetch all staking positions from Indigo.
            # Indigo retired the /api/v1/* paths (they now return HTML 404);
            # current endpoints are un-versioned with snake_case fields.
            url = f"{INDIGO_API_BASE}/api/staking-positions"
            response = await client.get(url)

            if response.status_code != 200:
                logger.warning(
                    f"[Indigo] staking-positions returned HTTP {response.status_code} "
                    f"for {url} — body: {response.text[:200]!r}"
                )
                return None

            positions = response.json()

            # Shape validation: Indigo renamed every field once already. A
            # 200 whose entries carry no 'owner' key would make EVERY wallet
            # look confirmed-empty — treat schema drift as indeterminate.
            # An EMPTY list is drift-shaped too: this API demonstrably holds
            # thousands of staking records, so [] is never a universal exit.
            if not positions:
                logger.warning(
                    "[Indigo] staking-positions returned an empty list — the "
                    "API normally holds thousands of records; treating the "
                    "scan as indeterminate, not a confirmed exit"
                )
                return None
            if not any(
                isinstance(p, dict) and 'owner' in p for p in positions
            ):
                logger.warning(
                    "[Indigo] staking-positions response shape drift — no "
                    "'owner' field in any entry; treating scan as indeterminate"
                )
                return None

            # Find positions matching this payment credential
            user_positions = []
            total_staked = 0

            for pos in positions:
                if pos.get('owner') in creds:
                    staked = pos.get('staked_indy', 0)
                    total_staked += staked
                    user_positions.append({
                        'staked_indy_raw': staked,
                        'staked_indy': staked / 1_000_000,
                        'snapshot_ada': pos.get('snapshot_ada', 0) / 1_000_000,
                        'slot': pos.get('slot'),
                        'output_hash': pos.get('output_hash'),
                        'owner': pos.get('owner'),
                    })

            if not user_positions:
                # The API answered and none of the creds own a position —
                # a confirmed empty, distinct from fetch failure (None)
                return {
                    'protocol': 'Indigo',
                    'address': address,
                    'positions': [],
                    'total_staked_indy': 0,
                    'position_count': 0,
                    'confirmed_empty': True,
                }

            return {
                'protocol': 'Indigo',
                'address': address,
                'positions': user_positions,
                'total_staked_indy': total_staked / 1_000_000,
                'position_count': len(user_positions)
            }

        except Exception as e:
            logger.error(f"Error getting Indigo staking: {e}")
            return None

    async def get_indigo_cdps(self, address: str, payment_creds: Optional[List[str]] = None) -> Optional[Dict]:
        """
        Get Indigo Protocol CDP (loan) positions for an address.
        Uses Indigo Analytics API /api/cdps endpoint (un-versioned; the old
        /api/v1/loans path is dead).
        Each CDP has collateral (ADA), minted iAsset amount, and iAsset type.

        payment_creds: optional stake-account-wide credential set.
        """
        try:
            creds = self._resolve_cred_set(address, payment_creds)
            if not creds:
                return None

            client = get_client("blockfrost", timeout=15.0)

            url = f"{INDIGO_API_BASE}/api/cdps"
            response = await client.get(url)

            if response.status_code != 200:
                logger.warning(
                    f"[Indigo] cdps returned HTTP {response.status_code} "
                    f"for {url} — body: {response.text[:200]!r}"
                )
                return None

            loans = response.json()

            # Same shape validation as staking: schema drift must be
            # indeterminate, never a confirmed empty — and an empty list
            # from an API that normally holds hundreds of CDPs is
            # drift-shaped too
            if not loans:
                logger.warning(
                    "[Indigo] cdps returned an empty list — treating the "
                    "scan as indeterminate, not a confirmed exit"
                )
                return None
            if not any(
                isinstance(l, dict) and 'owner' in l for l in loans
            ):
                logger.warning(
                    "[Indigo] cdps response shape drift — no 'owner' field "
                    "in any entry; treating scan as indeterminate"
                )
                return None

            user_cdps = []
            total_collateral_ada = 0

            for loan in loans:
                if loan.get('owner') not in creds:
                    continue

                asset = loan.get('asset', 'iUSD')
                collateral_lovelace = loan.get('collateralAmount', 0)
                minted_raw = loan.get('mintedAmount', 0)

                collateral_ada = float(collateral_lovelace) / 1_000_000
                minted_amount = float(minted_raw) / 1_000_000  # 6 decimals for all iAssets

                if collateral_ada <= 0 and minted_amount <= 0:
                    continue

                total_collateral_ada += collateral_ada

                user_cdps.append({
                    'asset': asset,
                    'collateral_ada': collateral_ada,
                    'minted_amount': minted_amount,
                    'min_collateral_ratio': 150,  # Indigo governance param
                    'output_hash': loan.get('outputHash', ''),
                })

            if not user_cdps:
                # Confirmed empty — the API answered with no matching CDPs
                return {
                    'protocol': 'Indigo',
                    'address': address,
                    'cdps': [],
                    'total_collateral_ada': 0,
                    'cdp_count': 0,
                    'confirmed_empty': True,
                }

            return {
                'protocol': 'Indigo',
                'address': address,
                'cdps': user_cdps,
                'total_collateral_ada': total_collateral_ada,
                'cdp_count': len(user_cdps),
            }

        except Exception as e:
            logger.error(f"Error getting Indigo CDPs: {e}")
            return None

    async def get_indigo_stability_pool(self, address: str) -> Optional[Dict]:
        """
        Get Indigo Protocol Stability Pool positions for an address.

        DISABLED: the old /api/v1/stability-pools/accounts endpoint is dead and
        the un-versioned API only exposes pool-level data (/api/stability-pools),
        not per-account deposits. Returns None until a per-account endpoint is
        confirmed. Users deposit iAssets into stability pools to earn
        liquidation premiums.
        """
        logger.debug(
            "[Indigo] stability-pool lookup disabled — no per-account endpoint "
            "on the current analytics API"
        )
        return None

    async def _get_indigo_stability_pool_disabled(self, address: str) -> Optional[Dict]:
        """Legacy stability-pool parser, kept for when a per-account endpoint returns."""
        try:
            payment_cred = self._get_payment_credential(address)
            if not payment_cred:
                return None

            client = get_client("blockfrost", timeout=15.0)

            response = await client.get(
                f"{INDIGO_API_BASE}/api/v1/stability-pools/accounts"
            )

            if response.status_code != 200:
                logger.error(f"Indigo stability pools API error: {response.status_code}")
                return None

            accounts = response.json()
            deposits_by_asset = {}

            for acct in accounts:
                if acct.get('owner') != payment_cred:
                    continue

                asset = acct.get('asset', 'iUSD')
                snapshot_d = acct.get('snapshotD', '0')

                try:
                    deposit_scaled = float(snapshot_d)
                except (ValueError, TypeError):
                    deposit_scaled = 0

                if deposit_scaled <= 0:
                    continue

                # snapshotD is scaled by 1e18 (pool math precision),
                # then the iAsset amount itself has 6 decimals
                deposit_amount = deposit_scaled / (10 ** 18) / (10 ** 6)

                if deposit_amount < 0.000001:
                    continue

                if asset not in deposits_by_asset:
                    deposits_by_asset[asset] = {
                        'deposited': 0.0,
                        'position_count': 0,
                    }

                deposits_by_asset[asset]['deposited'] += deposit_amount
                deposits_by_asset[asset]['position_count'] += 1

            if not deposits_by_asset:
                return None

            sp_positions = []
            for asset, data in deposits_by_asset.items():
                sp_positions.append({
                    'asset': asset,
                    'deposited': data['deposited'],
                    'position_count': data['position_count'],
                })

            return {
                'protocol': 'Indigo',
                'address': address,
                'stability_pool': sp_positions,
                'pool_count': len(sp_positions),
            }

        except Exception as e:
            logger.error(f"Error getting Indigo Stability Pool: {e}")
            return None

    def _get_payment_credential(self, address: str) -> Optional[str]:
        """Extract payment credential (key hash) from a Cardano address."""
        try:
            hrp, data = bech32.bech32_decode(address)
            if data is None:
                return None

            decoded = bech32.convertbits(data, 5, 8, False)
            if decoded is None or len(decoded) < 29:
                return None

            # CIP-19: only extract user key-hash payment credentials (types 0, 2, 6),
            # never shared DApp script-hash Franken addresses (types 1, 3, 7)
            addr_type = (decoded[0] >> 4) & 0x0f
            if addr_type not in (0, 2, 6):
                return None

            # First byte is header, next 28 bytes are payment credential
            return bytes(decoded[1:29]).hex()

        except Exception as e:
            logger.error(f"Error decoding address: {e}")
            return None

    # Wallet-context resolution cache TTL — a stake account's address set
    # changes rarely; 24 h matches the staking cache. There is NO stale
    # fallback here: on Koios failure the resolver returns the
    # single-address context (resolved=False), i.e. pre-P2 behavior.
    WALLET_CONTEXT_TTL = 24 * 3600

    def _fallback_wallet_context(self, address: str) -> Dict:
        """Single-address context — the pre-P2 behavior."""
        own_cred = self._get_payment_credential(address)
        return {
            'address': address,
            'stake_address': None,
            'addresses': [address],
            'koios_addresses': [],
            'payment_creds': [own_cred] if own_cred else [],
            'resolved': False,
        }

    async def resolve_wallet_context(self, address: str) -> Dict:
        """
        Resolve the FULL identity of the wallet owning `address`:
        every payment address (and payment credential) of its stake account.

        A stake account commonly has many HD payment addresses — the user's
        main wallet has six distinct payment credentials — and positions can
        be opened from any of them. Owner-matching against only the stored
        address's credential finds positions by luck (assessment bug #6).

        Uses Koios account_addresses (one call per stake account, cached
        24 h); payment credentials are derived locally from the addresses.
        Falls back to a single-address context if the address has no stake
        component or Koios is unavailable.
        """
        from database import get_cache, set_cache
        from services.cardano import _derive_stake_key_local

        try:
            stake_address = _derive_stake_key_local(address)
        except Exception:
            stake_address = None
        if not stake_address:
            # Enterprise/script address without a stake component
            return self._fallback_wallet_context(address)

        cache_key = f"wallet_context_{stake_address}"
        try:
            cached = await get_cache(cache_key)
            if cached and cached.get('payment_creds'):
                if address not in cached.get('addresses', []):
                    # Koios lag: include the queried address itself and
                    # PERSIST the merge — a local-only copy would make
                    # sibling rows resolve divergent contexts and break the
                    # credential partition (drift double-count).
                    # koios_addresses stays untouched: it records what the
                    # chain has seen, which gates representative eligibility.
                    # Appends are capped so a pathological caller cannot grow
                    # the cached row without bound.
                    appended = (
                        len(cached.get('addresses', []))
                        - len(cached.get('koios_addresses', []))
                    )
                    if appended >= 100:
                        logger.warning(
                            f"[WalletContext] append cap reached for "
                            f"{stake_address[:20]}... ({appended} non-Koios "
                            f"addresses) — serving unmerged context"
                        )
                        return cached
                    cached = dict(cached)
                    cached['addresses'] = cached['addresses'] + [address]
                    own = self._get_payment_credential(address)
                    if own and own not in cached['payment_creds']:
                        cached['payment_creds'] = cached['payment_creds'] + [own]
                    try:
                        await set_cache(cache_key, cached, self.WALLET_CONTEXT_TTL)
                    except Exception as e:
                        logger.debug(f"[WalletContext] cache update failed: {e}")
                return cached
        except Exception as e:
            logger.debug(f"[WalletContext] cache read failed: {e}")

        try:
            client = get_client("koios", timeout=15.0)
            resp = await client.post(
                f"{KOIOS_API_BASE}/account_addresses",
                json={"_stake_addresses": [stake_address]},
            )
            if resp.status_code != 200:
                logger.warning(
                    f"[WalletContext] Koios account_addresses returned HTTP "
                    f"{resp.status_code} for {stake_address[:20]}... — "
                    f"falling back to single-address context"
                )
                return self._fallback_wallet_context(address)

            rows = resp.json() or []
            koios_addresses = []
            for row in rows:
                koios_addresses.extend(row.get('addresses') or [])
            addresses = list(koios_addresses)
            if address not in addresses:
                addresses.append(address)

            payment_creds = []
            seen = set()
            for a in addresses:
                cred = self._get_payment_credential(a)
                if cred and cred not in seen:
                    seen.add(cred)
                    payment_creds.append(cred)

            context = {
                'address': address,
                'stake_address': stake_address,
                'addresses': addresses,
                # Chain-observed addresses only — gates representative
                # eligibility in the scan-identity partition
                'koios_addresses': koios_addresses,
                'payment_creds': payment_creds,
                'resolved': True,
            }
            try:
                await set_cache(cache_key, context, self.WALLET_CONTEXT_TTL)
            except Exception as e:
                logger.debug(f"[WalletContext] cache write failed: {e}")

            logger.info(
                f"[WalletContext] {stake_address[:20]}... resolved to "
                f"{len(addresses)} addresses / {len(payment_creds)} payment creds"
            )
            return context

        except Exception as e:
            logger.warning(
                f"[WalletContext] Koios resolution failed for "
                f"{stake_address[:20]}...: {e} — falling back to "
                f"single-address context"
            )
            return self._fallback_wallet_context(address)

    def _resolve_cred_set(self, address: str, payment_creds: Optional[List[str]]) -> Optional[set]:
        """Credential set for owner-matching: the provided account-wide set,
        or the address's own credential (pre-P2 behavior) when none given."""
        if payment_creds:
            return set(payment_creds)
        own = self._get_payment_credential(address)
        return {own} if own else None

    # GraphQL query for Agora LQ stakes by payment credential.
    # stakedAmount is already denominated in whole LQ (Float), not raw units.
    LIQWID_STAKES_QUERY = (
        "query($input: AgoraStakesInput!) {"
        " agora { data { stakes(input: $input) {"
        " page perPage pagesCount totalCount"
        " results { txId owner stakedAmount delegatedTo }"
        " } } } }"
    )

    async def get_liqwid_staking(self, address: str, payment_creds: Optional[List[str]] = None) -> Optional[Dict]:
        """
        Get Liqwid Finance Agora staking positions for an address.

        Queries the official Liqwid GraphQL API by payment credential.
        Replaces the retired Blockfrost scan of the staking contract, which
        paged through 3,000+ UTxOs and missed positions on the migrated
        contract.

        payment_creds: optional stake-account-wide credential set — the
        GraphQL paymentKeys argument accepts a list, so the whole account is
        one query.
        """
        try:
            creds = self._resolve_cred_set(address, payment_creds)
            if not creds:
                return None

            client = get_client("liqwid_graphql", timeout=15.0)

            results = []
            page = 0
            while True:
                resp = await client.post(
                    LIQWID_GRAPHQL_API,
                    json={
                        "query": self.LIQWID_STAKES_QUERY,
                        "variables": {"input": {
                            "paymentKeys": sorted(creds),
                            "page": page,
                            "perPage": 100,
                        }},
                    },
                )

                if resp.status_code != 200:
                    logger.warning(
                        f"[Liqwid] GraphQL returned HTTP {resp.status_code} "
                        f"— body: {resp.text[:200]!r}"
                    )
                    return None

                payload = resp.json()
                if payload.get('errors'):
                    logger.warning(f"[Liqwid] GraphQL errors: {payload['errors']}")
                    return None

                stakes = (
                    payload.get('data', {})
                    .get('agora', {})
                    .get('data', {})
                    .get('stakes', {})
                ) or {}
                results.extend(stakes.get('results') or [])

                pages_count = stakes.get('pagesCount', 0)
                page += 1
                if page >= pages_count:
                    break
                if page >= 50:  # pagesCount is untrusted input — hard cap
                    logger.warning(
                        f"[Liqwid] pagination capped at 50 pages "
                        f"(pagesCount={pages_count}) for {address[:20]}..."
                    )
                    break

            positions = []
            total_staked_lq = 0.0

            for stake in results:
                # Defense in depth: only count stakes owned by a requested
                # credential, whatever the API chooses to return
                if stake.get('owner') not in creds:
                    logger.warning(
                        f"[Liqwid] GraphQL returned stake owned by unrequested "
                        f"cred {str(stake.get('owner'))[:16]}... — skipped"
                    )
                    continue
                staked_lq = float(stake.get('stakedAmount') or 0)
                if staked_lq <= 0:
                    continue

                # txId is "<tx_hash>-<output_index>"
                tx_id = stake.get('txId') or ''
                tx_hash, _, output_index = tx_id.rpartition('-')

                total_staked_lq += staked_lq
                positions.append({
                    'tx_hash': tx_hash or tx_id,
                    'output_index': int(output_index) if output_index.isdigit() else None,
                    'staked_lq_raw': round(staked_lq * 1_000_000),
                    'staked_lq': staked_lq,
                    'delegated_to': stake.get('delegatedTo'),
                    'owner': stake.get('owner'),
                })

            if not positions:
                logger.info(f"[Liqwid] No Agora stakes for {address[:20]}...")
                # Every page answered 200 — confirmed empty
                return {
                    'protocol': 'Liqwid',
                    'address': address,
                    'positions': [],
                    'total_staked_lq': 0,
                    'position_count': 0,
                    'confirmed_empty': True,
                }

            logger.info(
                f"[Liqwid] Found {len(positions)} Agora stakes, "
                f"{total_staked_lq:.2f} LQ for {address[:20]}..."
            )
            return {
                'protocol': 'Liqwid',
                'address': address,
                'positions': positions,
                'total_staked_lq': total_staked_lq,
                'position_count': len(positions)
            }

        except Exception as e:
            logger.error(f"Error getting Liqwid staking: {e}")
            return None

    async def get_strike_staking(self, address: str, payment_creds: Optional[List[str]] = None) -> Optional[Dict]:
        """
        Get Strike Finance staking positions for an address.
        Uses 1-call indexed NFT lookup (`/addresses/{contract}/utxos/{nft_policy}{cred}`)
        for Iagon Insight / Blockfrost, falling back to bounded parallel page scan
        only if the endpoint does not support or honor asset filtering.

        payment_creds: optional stake-account-wide credential set — staking
        NFT asset names are payment credentials, matched locally.
        """
        try:
            creds = self._resolve_cred_set(address, payment_creds)
            if not creds:
                return None
            payment_cred = next(iter(creds))  # for log lines only
            hdrs = await self._get_headers()
            if is_iagon_auth_in_cooldown(hdrs):
                return None

            # Fast path: 1-call indexed lookup per payment credential
            sem = asyncio.Semaphore(5)

            async def fetch_indexed(cred: str):
                nft_unit = f"{STRIKE_STAKING_NFT_POLICY}{cred}"
                async with sem:
                    try:
                        resp = await blockfrost_fetch(
                            f"/addresses/{STRIKE_STAKING_ADDRESS}/utxos/{nft_unit}",
                            headers=hdrs,
                            timeout=15.0,
                        )
                    except Exception as e:
                        logger.warning(f"[Strike] Indexed lookup failed for {cred[:12]}...: {e}")
                        return ("fallback", [])

                    if resp.status_code in (402, 403):
                        if record_iagon_auth_error(resp.status_code, hdrs):
                            logger.warning(
                                f"[Strike] Iagon Insight returned HTTP {resp.status_code} — "
                                "configure Iagon Insight key in Settings or IAGON_API_KEY. "
                                "Suppressing repeated auth errors for 60s."
                            )
                        return ("auth_error", [])
                    if resp.status_code == 404:
                        return ("ok", [])
                    if resp.status_code == 200:
                        rows = resp.json()
                        if not isinstance(rows, list):
                            return ("fallback", [])
                        # Verify the server actually filtered by nft_unit (guards against
                        # unfiltered mirrors returning arbitrary page 1 UTxOs).
                        for u in rows:
                            has_nft = any(a.get("unit") == nft_unit for a in u.get("amount", []))
                            if not has_nft:
                                return ("fallback", [])
                        return ("ok", rows)
                    return ("fallback", [])

            indexed_results = await asyncio.gather(*[fetch_indexed(c) for c in sorted(creds)])
            if any(status == "auth_error" for status, _ in indexed_results):
                return None

            if all(status == "ok" for status, _ in indexed_results):
                all_utxos = [u for _, rows in indexed_results for u in rows]
                saw_terminator = True
                unrecovered_pages = []
                logger.info(f"[Strike] Indexed lookup returned {len(all_utxos)} matching UTxO(s) for {len(creds)} cred(s)")
            else:
                # Fallback: legacy parallel page scan
                async def fetch_page(pg):
                    async with sem:
                        try:
                            resp = await blockfrost_fetch(
                                f"/addresses/{STRIKE_STAKING_ADDRESS}/utxos",
                                headers=hdrs,
                                params={"count": 100, "page": pg},
                                timeout=15.0
                            )
                            if resp.status_code in (402, 403):
                                if record_iagon_auth_error(resp.status_code, hdrs):
                                    logger.warning(
                                        f"[Strike] Iagon Insight returned HTTP {resp.status_code} — "
                                        "aborting page scan."
                                    )
                                return "auth_error"
                            if resp.status_code == 200:
                                return resp.json()
                            elif resp.status_code == 404:
                                return []
                            else:
                                logger.warning(f"[Strike] Page {pg} returned HTTP {resp.status_code}")
                                return None
                        except Exception as e:
                            logger.warning(f"[Strike] Page {pg} fetch failed: {e}")
                            return None

                first_page = await fetch_page(1)
                if first_page is None or first_page == "auth_error":
                    return None

                remaining = await asyncio.gather(
                    *[fetch_page(pg) for pg in range(2, 16)],
                    return_exceptions=True
                )

                saw_terminator = len(first_page) < 100
                all_utxos = list(first_page)
                failed_pages = []
                for i, result in enumerate(remaining):
                    pg = i + 2
                    if result == "auth_error":
                        return None
                    if isinstance(result, Exception) or result is None:
                        if isinstance(result, Exception):
                            logger.warning(f"[Strike] Page {pg} raised exception: {result}")
                        failed_pages.append(pg)
                    else:
                        if len(result) < 100:
                            saw_terminator = True
                        all_utxos.extend(result)

                unrecovered_pages = []
                if failed_pages:
                    logger.info(f"[Strike] Retrying {len(failed_pages)} failed pages sequentially...")
                    for pg in failed_pages:
                        try:
                            result = await fetch_page(pg)
                            if result == "auth_error":
                                return None
                            if result is None:
                                unrecovered_pages.append(pg)
                            else:
                                if len(result) < 100:
                                    saw_terminator = True
                                all_utxos.extend(result)
                        except Exception as e:
                            logger.warning(f"[Strike] Retry page {pg} failed: {e}")
                            unrecovered_pages.append(pg)

                logger.info(f"[Strike] Scanned {len(all_utxos)} UTxOs for PKH {payment_cred[:16]}...")

            # Search for UTxOs with user's staking NFT (dedup by tx_hash#output_index)
            total_staked = 0
            positions = []
            seen_utxos = set()

            for utxo in all_utxos:
                ref = (utxo.get('tx_hash'), utxo.get('output_index'))
                if ref in seen_utxos:
                    continue
                seen_utxos.add(ref)
                has_user_nft = False
                strike_amount = 0

                for asset in utxo.get('amount', []):
                    unit = asset.get('unit', '')
                    qty = int(asset.get('quantity', 0))

                    # Check if this UTxO has an NFT with any of the user's PKHs
                    if unit.startswith(STRIKE_STAKING_NFT_POLICY):
                        asset_name = unit[len(STRIKE_STAKING_NFT_POLICY):]
                        if asset_name in creds:
                            has_user_nft = True

                    # Check for STRIKE tokens
                    if unit.startswith(STRIKE_TOKEN_POLICY):
                        strike_amount = qty

                if has_user_nft and strike_amount > 0:
                    total_staked += strike_amount
                    positions.append({
                        'tx_hash': utxo.get('tx_hash'),
                        'output_index': utxo.get('output_index'),
                        'staked_strike_raw': strike_amount,
                        'staked_strike': strike_amount / 1_000_000
                    })

            if not positions:
                if unrecovered_pages or not saw_terminator:
                    # Pages missing, or the scan filled the whole window
                    # without reaching the contract's end — positions could
                    # exist beyond what was seen. Indeterminate, never a
                    # confirmed empty.
                    return None
                # Complete scan to the contract's end, no user NFT anywhere
                return {
                    'protocol': 'Strike',
                    'address': address,
                    'positions': [],
                    'total_staked_strike': 0,
                    'position_count': 0,
                    'confirmed_empty': True,
                }

            return {
                'protocol': 'Strike',
                'address': address,
                'positions': positions,
                'total_staked_strike': total_staked / 1_000_000,
                'position_count': len(positions)
            }

        except Exception as e:
            logger.error(f"Error getting Strike staking: {e}")
            return None

    async def get_strike_v2_positions(self, address: str, account_addresses: Optional[List[str]] = None) -> Optional[Dict]:
        """
        Get Strike Finance V2 trading account balance and vault positions.
        Uses the public Strike Finance API — no auth required for blockchain_address lookup.

        account_addresses: optional stake-account-wide address list. Strike V2
        accounts are keyed by blockchain address, so each address is probed
        (in parallel, capped at 12) and results deduplicate by account_id.

        Returns:
            Dict with v2_balance (ADA across trading accounts), vault_positions
            (list), total_vault_ada, or None if no V2 presence found.
        """
        try:
            client = get_client("strike_v2", timeout=10.0)

            # Step 1: Resolve blockchain address(es) → account_id + wallet_balance.
            # Own address first; dedupe while preserving order; cap the probe
            # fan-out so a large HD wallet can't blow the timeout budget.
            unique_addresses = list(dict.fromkeys(
                [address] + (account_addresses or [])
            ))
            probe_addresses = unique_addresses[:12]
            # A truncated probe list means unprobed addresses could hold
            # accounts — findings still count, but "empty" can't be confirmed
            probes_truncated = len(unique_addresses) > len(probe_addresses)

            probe_sem = asyncio.Semaphore(4)

            async def resolve_account(addr):
                # Returns account dict, "notfound" (404 — a POSITIVE
                # no-account answer), or None (fetch failure)
                async with probe_sem:
                    try:
                        resp = await client.get(
                            f"{STRIKE_V2_API_BASE}/v2/account",
                            params={"blockchain_address": addr}
                        )
                        if resp.status_code == 200:
                            return resp.json()
                        if resp.status_code == 404:
                            return "notfound"
                        # 429/5xx etc. is silent under-detection
                        logger.warning(
                            f"[Strike V2] account probe for {addr[:20]}... "
                            f"returned HTTP {resp.status_code} — positions on "
                            f"this address may be missed this scan"
                        )
                        return None
                    except Exception as e:
                        logger.debug(f"[Strike V2] account probe failed for {addr[:20]}: {e}")
                        return None

            accounts_raw = await asyncio.gather(
                *[resolve_account(a) for a in probe_addresses]
            )

            # account_id → wallet_balance (first occurrence wins)
            accounts = {}
            probe_failures = 0
            for acct in accounts_raw:
                if acct is None:
                    probe_failures += 1
                    continue
                if acct == "notfound" or not isinstance(acct, dict):
                    continue
                acct_id = acct.get("account_id")
                if acct_id and acct_id not in accounts:
                    accounts[acct_id] = float(acct.get("wallet_balance") or 0)

            # An empty trading account can still hold vault deposits —
            # only a missing account means no V2 presence at all.
            if not accounts:
                if probe_failures or probes_truncated:
                    return None
                # Every address positively answered "no account"
                return {
                    "account_id": None,
                    "account_ids": [],
                    "v2_balance": 0.0,
                    "vault_positions": [],
                    "total_vault_ada": 0.0,
                    "confirmed_empty": True,
                }

            account_id = next(iter(accounts))
            wallet_balance = sum(accounts.values())

            # Step 2: Vault positions per unique account
            raw_by_account = []
            vault_fetch_failed = False
            for acct_id in accounts:
                try:
                    vp_resp = await client.get(
                        f"{STRIKE_V2_API_BASE}/v2/vault/positions",
                        params={"account_id": acct_id}
                    )
                    if vp_resp.status_code == 200:
                        raw = vp_resp.json().get("positions") or []
                        if raw:
                            raw_by_account.append((acct_id, raw))
                    else:
                        vault_fetch_failed = True
                except Exception as e:
                    vault_fetch_failed = True
                    logger.warning(f"[Strike V2] Vault positions fetch failed for {address[:20]}: {e}")

            vault_positions = []
            if raw_by_account:
                # Fetch vault details (names + share prices) once for all accounts
                vault_map = {}
                try:
                    vaults_resp = await client.get(
                        f"{STRIKE_V2_API_BASE}/v2/vaults",
                        params={"status": "active"}
                    )
                    if vaults_resp.status_code == 200:
                        for v in vaults_resp.json().get("vaults", []):
                            vault_map[v["vault_id"]] = v
                    else:
                        logger.warning(
                            f"[Strike V2] vaults lookup returned HTTP "
                            f"{vaults_resp.status_code} — vault positions "
                            f"will be flagged unpriced"
                        )
                except Exception as e:
                    logger.warning(
                        f"[Strike V2] vaults lookup failed ({e}) — vault "
                        f"positions will be flagged unpriced"
                    )

                seen_vault_keys = set()
                for acct_id, raw_positions in raw_by_account:
                    for pos in raw_positions:
                        # One malformed vault must not abort the rest
                        try:
                            vault_id = pos.get("vault_id") or ""
                            if (acct_id, vault_id) in seen_vault_keys:
                                continue
                            vault_info = vault_map.get(vault_id, {})
                            shares = float(pos.get("shares") or 0)
                            raw_price = vault_info.get("share_price")
                            priced = raw_price is not None
                            share_price = float(raw_price) if priced else 1.0
                            if not priced:
                                logger.warning(
                                    f"[Strike V2] No active-vault share price "
                                    f"for vault {vault_id[:8]} — valuing at "
                                    f"share_price=1, flagged priced=false"
                                )
                            value_ada = shares * share_price
                            vault_positions.append({
                                "vault_id": vault_id,
                                "vault_name": vault_info.get("name")
                                or pos.get("name")
                                or f"Vault {vault_id[:8]}",
                                "shares": shares,
                                "share_price": share_price,
                                "value_ada": value_ada,
                                "priced": priced,
                                "share_price_source": "vaults_api" if priced else "fallback",
                            })
                            seen_vault_keys.add((acct_id, vault_id))
                        except Exception as e:
                            logger.warning(
                                f"[Strike V2] Skipping malformed vault position "
                                f"{str(pos)[:120]!r}: {e}"
                            )

            total_vault_ada = sum(p["value_ada"] for p in vault_positions)

            # No balance and no vaults: nothing to report. If every lookup
            # answered, the account is POSITIVELY empty; a failed vault
            # fetch or a truncated probe list means positions may exist
            # unseen, so stay indeterminate.
            if wallet_balance <= 0 and not vault_positions:
                if probe_failures or vault_fetch_failed or probes_truncated:
                    return None
                return {
                    "account_id": account_id,
                    "account_ids": list(accounts),
                    "v2_balance": 0.0,
                    "vault_positions": [],
                    "total_vault_ada": 0.0,
                    "confirmed_empty": True,
                }

            logger.info(
                f"[Strike V2] {address[:20]}... balance={wallet_balance:.2f} ADA, "
                f"accounts={len(accounts)}, vaults={len(vault_positions)}, "
                f"vault_total={total_vault_ada:.2f} ADA"
            )

            return {
                "account_id": account_id,
                "account_ids": list(accounts),
                "v2_balance": wallet_balance,
                "vault_positions": vault_positions,
                "total_vault_ada": total_vault_ada,
            }

        except Exception as e:
            logger.error(f"[Strike V2] Error for {address[:20]}: {e}")
            return None

    async def get_iagon_staking(self, address: str) -> Optional[Dict]:
        """
        Get Iagon staking position for an address.

        Checks all 3 Iagon staking contracts (old, operator, delegated).
        Uses incremental scanning — caches last-scanned block height and
        accumulated deposit/withdrawal totals so subsequent calls only
        scan new transactions.

        Uses a global semaphore (_iagon_scan_semaphore) to limit concurrent
        scans — each scan makes many Blockfrost API calls and running 44+
        in parallel overwhelms rate limits.
        """
        from database import get_cache, set_cache

        async with _iagon_scan_semaphore:
            return await self._get_iagon_staking_inner(address)

    async def _get_iagon_staking_inner(self, address: str) -> Optional[Dict]:
        """Inner implementation of Iagon staking scan (called under semaphore)."""
        from database import get_cache, set_cache

        try:
            client = get_client("blockfrost", timeout=15.0)

            # Load incremental scan state from persistent cache (7-day TTL)
            # Version marker: bump when calculation logic changes to invalidate stale data
            SCAN_STATE_VERSION = 6  # v6: force one rescan post-deploy so pre-existing rows that may
            # have skipped a transaction due to a failed UTxO fetch (fixed by this change; see
            # scan_had_failures below) are never trusted as a resume point without being re-verified
            scan_key = f"iagon_scan_state_{address}"
            scan_state = await get_cache(scan_key)

            # Track flows through STAKING CONTRACTS ONLY (not batcher).
            # Key insight from on-chain analysis:
            #   - Principal deposits/withdrawals go through staking contract addresses
            #   - Reward claims go through the batcher ONLY
            # By ignoring batcher-only flows, we get accurate staked = deposits - withdrawals.
            staking_deposits = 0
            staking_withdrawals = 0
            total_rewards = 0  # informational: batcher-only outflows (reward claims)
            from_block = None

            if scan_state and scan_state.get('version') == SCAN_STATE_VERSION:
                staking_deposits = scan_state.get('staking_deposits', 0)
                staking_withdrawals = scan_state.get('staking_withdrawals', 0)
                total_rewards = scan_state.get('total_rewards', 0)
                from_block = scan_state.get('last_block_height')
                logger.info(f"[Iagon] Resuming scan for {address[:20]}... from block {from_block}, "
                           f"staked={(staking_deposits - staking_withdrawals)/1_000_000:.2f} IAG")
            elif scan_state:
                logger.info(f"[Iagon] Discarding stale v{scan_state.get('version', 1)} scan state for {address[:20]}... (need v{SCAN_STATE_VERSION})")

            # Fetch transactions (incremental if we have scan state)
            all_txs = []
            page = 1

            while True:
                params = {"count": 100, "page": page, "order": "asc"}
                if from_block:
                    # Start from next block to avoid re-processing already-counted txs
                    params["from"] = str(from_block + 1)

                response = await blockfrost_fetch(
                    f"/addresses/{address}/transactions",
                    headers=await self._get_headers(),
                    params=params,
                    timeout=30.0
                )

                if response.status_code != 200:
                    break

                txs = response.json()
                if not txs:
                    break

                all_txs.extend(txs)
                if len(txs) < 100:
                    break  # Last page
                page += 1

            logger.info(f"[Iagon] Scanned {len(all_txs)} {'new ' if from_block else ''}transactions "
                       f"across {page} pages for {address[:20]}...")

            # If incremental and no new txs, return cached result
            if from_block and not all_txs:
                net_staked = staking_deposits - staking_withdrawals
                if net_staked <= 0:
                    return None
                return {
                    'protocol': 'Iagon',
                    'address': address,
                    'total_staked_iag': net_staked / 1_000_000,
                    'total_deposited': staking_deposits / 1_000_000,
                    'total_withdrawn': staking_withdrawals / 1_000_000,
                    'total_rewards_claimed': total_rewards / 1_000_000,
                    'position_count': 1,
                    'contract': 'multiple'
                }

            if not all_txs and not scan_state:
                return None

            # Fetch UTxOs in parallel batches (5 concurrent to respect Blockfrost limits)
            sem = asyncio.Semaphore(5)

            async def fetch_tx_utxos(tx_hash):
                async with sem:
                    try:
                        resp = await blockfrost_fetch(
                            f"/txs/{tx_hash}/utxos",
                            headers=await self._get_headers(),
                            timeout=30.0
                        )
                        if resp.status_code == 200:
                            return resp.json()
                        else:
                            logger.warning(f"[Iagon] UTxO fetch for tx {tx_hash[:16]} returned HTTP {resp.status_code}")
                            return None
                    except Exception as e:
                        logger.warning(f"[Iagon] UTxO fetch for tx {tx_hash[:16]} failed: {e}")
                        return None

            if all_txs:
                utxo_results = await asyncio.gather(
                    *[fetch_tx_utxos(tx['tx_hash']) for tx in all_txs],
                    return_exceptions=True
                )

                # Track last block for incremental scan
                last_block = from_block or 0
                # True if any UTxO fetch in this scan failed. A failed tx's
                # IAG flow is skipped below (`continue`), so its flow is
                # never counted this run. If we still advanced/saved
                # last_block_height past it, the next incremental scan would
                # start after it and that flow would be permanently lost
                # (see ABCT-IAGON-SCANSTATE-FIX-2026-09-28).
                scan_had_failures = False

                for i, tx_data in enumerate(utxo_results):
                    if isinstance(tx_data, Exception) or tx_data is None:
                        scan_had_failures = True
                        continue

                    tx_block = all_txs[i].get('block_height', 0)
                    if tx_block > last_block:
                        last_block = tx_block

                    # Calculate IAG flows separately for staking contracts vs batcher
                    staking_receives = 0  # IAG received by staking contracts
                    staking_sends = 0     # IAG sent from staking contracts
                    batcher_receives = 0  # IAG received by batcher
                    batcher_sends = 0     # IAG sent from batcher
                    user_receives_iag = 0

                    for inp in tx_data.get('inputs', []):
                        for amt in inp.get('amount', []):
                            if amt['unit'] == IAGON_IAG_ASSET:
                                qty = int(amt['quantity'])
                                if inp['address'] in IAGON_STAKING_CONTRACT_ADDRESSES:
                                    staking_sends += qty
                                elif inp['address'] == IAGON_BATCHER_ADDRESS:
                                    batcher_sends += qty

                    for out in tx_data.get('outputs', []):
                        for amt in out.get('amount', []):
                            if amt['unit'] == IAGON_IAG_ASSET:
                                qty = int(amt['quantity'])
                                if out['address'] == address:
                                    user_receives_iag += qty
                                elif out['address'] in IAGON_STAKING_CONTRACT_ADDRESSES:
                                    staking_receives += qty
                                elif out['address'] == IAGON_BATCHER_ADDRESS:
                                    batcher_receives += qty

                    # Track staking contract flows (principal deposits/withdrawals)
                    net_to_staking = staking_receives - staking_sends
                    if net_to_staking > 0:
                        staking_deposits += net_to_staking
                    elif net_to_staking < 0:
                        staking_withdrawals += abs(net_to_staking)

                    # Track batcher-only flows as reward claims (informational)
                    if staking_sends == 0 and staking_receives == 0:
                        net_batcher = batcher_receives - batcher_sends
                        if net_batcher < 0 and user_receives_iag > 0:
                            total_rewards += user_receives_iag

                # Save scan state persistently (7-day TTL) — but only if every
                # UTxO fetch in this scan succeeded. Saving a state that
                # advanced past a failed fetch would make the skipped
                # transaction's IAG flow permanently unrecoverable (the next
                # scan resumes after it and never retries it). Leaving the
                # previous scan state untouched means the next scan retries
                # this same range from scratch, self-healing like a full
                # rescan does.
                if scan_had_failures:
                    failed_count = sum(
                        1 for r in utxo_results
                        if isinstance(r, Exception) or r is None
                    )
                    logger.warning(
                        f"[Iagon] Not saving scan state for {address[:20]}... — "
                        f"{failed_count} UTxO fetch(es) failed this scan; "
                        f"will retry from block {from_block if from_block else 'genesis'} next time"
                    )
                else:
                    await set_cache(scan_key, {
                        'version': SCAN_STATE_VERSION,
                        'staking_deposits': staking_deposits,
                        'staking_withdrawals': staking_withdrawals,
                        'total_rewards': total_rewards,
                        'last_block_height': last_block
                    }, ttl_seconds=604800)

            net_staked = staking_deposits - staking_withdrawals

            logger.info(f"[Iagon] {address[:20]}... staked={net_staked/1_000_000:.2f} IAG "
                         f"(deposits={staking_deposits/1_000_000:.2f}, withdrawals={staking_withdrawals/1_000_000:.2f}, "
                         f"rewards_claimed={total_rewards/1_000_000:.2f})")

            if net_staked <= 0:
                return None

            return {
                'protocol': 'Iagon',
                'address': address,
                'total_staked_iag': net_staked / 1_000_000,
                'total_deposited': staking_deposits / 1_000_000,
                'total_withdrawn': staking_withdrawals / 1_000_000,
                'total_rewards_claimed': total_rewards / 1_000_000,
                'position_count': 1,
                'contract': 'multiple'
            }

        except Exception as e:
            logger.error(f"Error getting Iagon staking: {e}")
            return None

    async def get_indigo_pending_rewards(self, address: str, payment_creds: Optional[List[str]] = None) -> Optional[Dict]:
        """
        Get pending INDY and ADA rewards from Indigo Protocol.
        Uses Indigo Analytics API to fetch pending rewards.
        Indigo stakers earn both INDY and ADA rewards.

        The snapshotAda field represents the ADA snapshot used for rewards calculation.
        The lockedAmount represents locked INDY that may include accumulated rewards.
        """
        try:
            creds = self._resolve_cred_set(address, payment_creds)
            if not creds:
                return None

            client = get_client("blockfrost", timeout=15.0)

            # Fetch staking positions from the current un-versioned endpoint
            # (the old /api/v1/staking/positions path is dead)
            url = f"{INDIGO_API_BASE}/api/staking-positions"
            response = await client.get(url)

            if response.status_code != 200:
                logger.warning(
                    f"[Indigo] staking-positions returned HTTP {response.status_code} "
                    f"for {url} — body: {response.text[:200]!r}"
                )
                return None

            positions_data = response.json()

            # Find user's positions
            total_staked = 0
            snapshot_ada = 0

            for pos in positions_data:
                if pos.get('owner') in creds:
                    staked = pos.get('staked_indy', 0) / 1_000_000
                    ada_snapshot = pos.get('snapshot_ada', 0) / 1_000_000
                    total_staked += staked
                    snapshot_ada += ada_snapshot
                    logger.info(
                        f"Indigo position: staked={staked:.2f}, snapshotAda={ada_snapshot:.2f}"
                    )

            # The current API's locked_amount is a JSON string of per-epoch lock
            # snapshots ({epoch: [amount, timestamp]}) — the same lock repeats
            # across epochs, so the old locked-minus-staked pending heuristic
            # would over-count. Actual pending rewards require an epoch-based
            # calculation this API doesn't expose; report 0 and link to the app.
            return {
                'protocol': 'Indigo',
                'pending_indy': 0,
                'pending_ada': 0,  # ADA rewards need to be checked in app
                'total_staked': total_staked,
                'ada_backing': snapshot_ada,  # ADA collateral backing the position
                'reward_tokens': ['INDY', 'ADA'],
                'rewards_url': 'https://app.indigoprotocol.io/earn'
            }

        except Exception as e:
            logger.error(f"Error fetching Indigo rewards: {e}")
            return None

    async def _get_indigo_apy(self, client: httpx.AsyncClient) -> Optional[float]:
        """
        Fetch current Indigo staking APY.

        DISABLED: the old /api/v1/protocol/stats endpoint is dead and the
        current analytics API exposes no stats equivalent (probed 2026-07-12).
        No callers exist today; returns None until an endpoint is confirmed.
        """
        logger.debug(
            "[Indigo] APY lookup disabled — no stats endpoint on the current "
            "analytics API"
        )
        return None

    async def get_strike_pending_rewards(self, address: str, staking_data=None, payment_creds: Optional[List[str]] = None) -> Optional[Dict]:
        """
        Get pending STRIKE rewards.
        Calculated from staking duration and reward rate.

        Args:
            staking_data: Optional pre-fetched staking data to avoid re-scanning contracts.
            payment_creds: optional stake-account-wide credential set.
        """
        try:
            creds = self._resolve_cred_set(address, payment_creds)
            if not creds:
                return None

            # Reuse Phase 1 staking data if provided, otherwise fetch
            staking = staking_data or await self.get_strike_staking(address, payment_creds=payment_creds)
            if not staking or staking['total_staked_strike'] == 0:
                return None

            client = get_client("blockfrost", timeout=15.0)

            # Query Strike rewards contract for pending rewards
            # Strike uses epoch-based rewards distribution
            pending_strike = 0
            accumulated_rewards = 0

            # Check for pending rewards in the staking UTxOs datum
            response = await blockfrost_fetch(
                f"/addresses/{STRIKE_STAKING_ADDRESS}/utxos",
                headers=await self._get_headers(),
                params={"count": 100},
                timeout=15.0
            )

            if response.status_code == 200:
                utxos = response.json()
                for utxo in utxos:
                    # Check if this UTxO belongs to user
                    has_user_nft = False
                    for asset in utxo.get('amount', []):
                        unit = asset.get('unit', '')
                        if unit.startswith(STRIKE_STAKING_NFT_POLICY):
                            asset_name = unit[len(STRIKE_STAKING_NFT_POLICY):]
                            if asset_name in creds:
                                has_user_nft = True
                                break

                    if has_user_nft:
                        # Check for STRIKE tokens in the UTxO (accumulated rewards)
                        for asset in utxo.get('amount', []):
                            unit = asset.get('unit', '')
                            if unit.startswith(STRIKE_TOKEN_POLICY) and unit != f"{STRIKE_TOKEN_POLICY}":
                                # This might be accumulated rewards in the staking UTxO
                                qty = int(asset.get('quantity', 0))
                                if qty > 0:
                                    accumulated_rewards += qty / 1_000_000

            return {
                'protocol': 'Strike',
                'pending_rewards': pending_strike,
                'accumulated_rewards': accumulated_rewards,
                'reward_token': 'STRIKE',
                'staked_amount': staking['total_staked_strike'],
                'rewards_url': 'https://app.strikefinance.org/perpetuals/ada'
            }

        except Exception as e:
            logger.error(f"Error fetching Strike rewards: {e}")
            return None

    async def get_liqwid_pending_rewards(self, address: str, staking_data=None) -> Optional[Dict]:
        """
        Get pending LQ rewards from Liqwid Finance via SundaeSwap rewards portal.

        Args:
            staking_data: Optional pre-fetched staking data to avoid re-scanning contracts.
        """
        try:
            # Get stake address from wallet address
            stake_address = await self._get_stake_address(address)

            client = get_client("blockfrost", timeout=15.0)

            pending_lq = 0
            claimed_lq = 0
            total_earned = 0

            if stake_address:
                try:
                    # Liqwid rewards API requires POST with stake address
                    response = await client.post(
                        f"{LIQWID_REWARDS_API}/rewards",
                        json={"stakeAddress": stake_address},
                        headers={"Content-Type": "application/json"}
                    )

                    if response.status_code == 200:
                        data = response.json()
                        rewards_data = data.get('rewards', {})
                        # Parse rewards data - structure: {epochNumber: {pending: X, claimed: Y}}
                        for epoch, epoch_data in rewards_data.items():
                            if isinstance(epoch_data, dict):
                                pending_lq += epoch_data.get('pending', 0) / 1_000_000
                                claimed_lq += epoch_data.get('claimed', 0) / 1_000_000
                        total_earned = pending_lq + claimed_lq
                        logger.info(f"Liqwid rewards for {stake_address[:20]}...: pending={pending_lq}, claimed={claimed_lq}")
                except Exception as e:
                    logger.warning(f"Could not fetch from Liqwid rewards API: {e}")

            # Reuse Phase 1 staking data if provided, otherwise fetch
            staking = staking_data if staking_data is not None else await self.get_liqwid_staking(address)
            staked_amount = staking['total_staked_lq'] if staking else 0

            return {
                'protocol': 'Liqwid',
                'pending_rewards': pending_lq,
                'claimed_rewards': claimed_lq,
                'total_earned': total_earned,
                'reward_token': 'LQ',
                'staked_amount': staked_amount,
                'rewards_url': 'https://liqwid-rewards.sundaeswap.finance/'
            }

        except Exception as e:
            logger.error(f"Error fetching Liqwid rewards: {e}")
            return None

        return None

    async def _get_stake_address(self, address: str) -> Optional[str]:
        """Get the stake address associated with a wallet address."""
        try:
            response = await blockfrost_fetch(
                f"/addresses/{address}",
                headers=await self._get_headers(),
                timeout=30.0
            )
            if response.status_code == 200:
                data = response.json()
                return data.get('stake_address')
        except Exception as e:
            logger.warning(f"Could not get stake address: {e}")
        return None

    async def get_surf_lending_positions(self, address: str) -> Optional[Dict]:
        """
        Get Surf Lending (formerly Flow Lending) staking positions.
        """
        try:
            payment_cred = self._get_payment_credential(address)
            if not payment_cred:
                return None

            client = get_client("blockfrost", timeout=15.0)

            # Try Surf Lending API
            try:
                response = await client.get(
                    f"{SURF_LENDING_API}/api/v1/positions/{address}"
                )
                if response.status_code == 200:
                    data = response.json()
                    return {
                        'protocol': 'Surf Lending',
                        'positions': data.get('positions', []),
                        'total_supplied': data.get('total_supplied', 0),
                        'total_borrowed': data.get('total_borrowed', 0),
                        'pending_rewards': data.get('pending_rewards', 0),
                        'apy': data.get('supply_apy')
                    }
            except Exception as e:
                logger.warning(f"Surf Lending API not available: {e}")

            # Fallback: Query on-chain data
            from services.defi_protocols.cardano.surf import SURF_STAKING_ADDRESS
            if not SURF_STAKING_ADDRESS:
                logger.warning("[Surf] No staking address configured for on-chain fallback — skipping")
                return None

            response = await blockfrost_fetch(
                f"/addresses/{SURF_STAKING_ADDRESS}/utxos",
                headers=await self._get_headers(),
                params={"count": 100},
                timeout=30.0
            )

            if response.status_code != 200:
                return None

            utxos = response.json()
            positions = []
            total_supplied = 0

            for utxo in utxos:
                inline_datum = utxo.get('inline_datum') or ''
                if payment_cred in inline_datum:
                    # Found user's position
                    ada_amount = 0
                    for asset in utxo.get('amount', []):
                        if asset.get('unit') == 'lovelace':
                            ada_amount = int(asset.get('quantity', 0)) / 1_000_000

                    if ada_amount > 0:
                        total_supplied += ada_amount
                        positions.append({
                            'tx_hash': utxo.get('tx_hash'),
                            'supplied_ada': ada_amount
                        })

            if positions:
                return {
                    'protocol': 'Surf Lending',
                    'address': address,
                    'positions': positions,
                    'total_supplied_ada': total_supplied,
                    'position_count': len(positions)
                }

        except Exception as e:
            logger.error(f"Error getting Surf Lending positions: {e}")
            return None

        return None

    async def get_all_pending_rewards(self, address: str) -> Dict:
        """
        Get all pending rewards across all supported protocols.
        Uses parallel fetching for all protocols simultaneously.
        """
        import asyncio

        rewards = {
            'address': address,
            'protocols': {},
            'total_pending_usd': 0  # Will be calculated with prices
        }

        # Fetch rewards from all protocols in parallel
        indigo_rewards, strike_rewards, liqwid_rewards = await asyncio.gather(
            self.get_indigo_pending_rewards(address),
            self.get_strike_pending_rewards(address),
            self.get_liqwid_pending_rewards(address),
            return_exceptions=True
        )

        if not isinstance(indigo_rewards, Exception) and indigo_rewards and indigo_rewards.get('pending_rewards', 0) > 0:
            rewards['protocols']['Indigo'] = indigo_rewards
        if not isinstance(strike_rewards, Exception) and strike_rewards:
            rewards['protocols']['Strike'] = strike_rewards
        if not isinstance(liqwid_rewards, Exception) and liqwid_rewards:
            rewards['protocols']['Liqwid'] = liqwid_rewards

        return rewards

    async def _get_token_logo_url(self, token_symbol: str) -> Optional[str]:
        """Get logo URL for a token using multiple fallback strategies.

        Tries in order:
        1. Database cache (ticker, policy_id, case-insensitive)
        2. Logostream API (dedicated logo service)
        3. NMKR fallback chain (Token Registry -> Blockfrost)
        """
        policy_id_for_symbol = None
        asset_id_for_symbol = None

        try:
            import aiosqlite
            from config import DATABASE_PATH

            async with connect_db() as db:
                # Strategy 1: Exact ticker match for cached logo
                async with db.execute("SELECT logo_url FROM token_metadata WHERE ticker = ? AND logo_url IS NOT NULL", (token_symbol,)) as cursor:
                    row = await cursor.fetchone()
                    if row and row[0]:
                        return row[0]

                # Strategy 2: Look up by policy_id from DEFI_PROTOCOLS
                for pid, info in DEFI_PROTOCOLS.items():
                    if info.get('token') == token_symbol:
                        policy_id_for_symbol = pid
                        # First check for logo_url
                        async with db.execute("SELECT logo_url FROM token_metadata WHERE policy_id = ? AND logo_url IS NOT NULL LIMIT 1", (pid,)) as cursor:
                            row = await cursor.fetchone()
                            if row and row[0]:
                                return row[0]
                        # Even without logo, grab the asset_id for NMKR fallback
                        async with db.execute("SELECT asset_id FROM token_metadata WHERE policy_id = ? LIMIT 1", (pid,)) as cursor:
                            row = await cursor.fetchone()
                            if row and row[0]:
                                asset_id_for_symbol = row[0]
                        break

                # Strategy 3: Case-insensitive ticker match
                async with db.execute("SELECT logo_url FROM token_metadata WHERE LOWER(ticker) = LOWER(?) AND logo_url IS NOT NULL LIMIT 1", (token_symbol,)) as cursor:
                    row = await cursor.fetchone()
                    if row and row[0]:
                        return row[0]
        except Exception as e:
            logger.error(f"Error in DB logo lookup for {token_symbol}: {e}")

        # Strategy 5: Use NMKR fallback chain (Token Registry -> Blockfrost)
        if policy_id_for_symbol:
            try:
                from services.nmkr_service import nmkr_service

                # Derive hex name from actual asset_id in DB, or encode ticker
                if asset_id_for_symbol and len(asset_id_for_symbol) > len(policy_id_for_symbol):
                    token_name_hex = asset_id_for_symbol[len(policy_id_for_symbol):]
                else:
                    token_name_hex = token_symbol.encode('utf-8').hex()

                logger.info(f"[DeFi Logo] NMKR fallback for {token_symbol}: policy={policy_id_for_symbol[:16]}..., hex={token_name_hex}")
                logo_url = await nmkr_service.get_token_logo_with_fallbacks(
                    policy_id_for_symbol,
                    token_name_hex,
                    ticker=token_symbol
                )
                if logo_url:
                    logger.info(f"[DeFi Logo] Got logo for {token_symbol} via NMKR fallback")
                    return logo_url
            except Exception as e:
                logger.error(f"NMKR fallback failed for {token_symbol}: {e}")

        return None

    async def get_all_staking_positions(
        self,
        address: str,
        previous_result: Dict = None,
        payment_creds: Optional[List[str]] = None,
        account_addresses: Optional[List[str]] = None,
    ) -> Dict:
        """
        Get all protocol staking positions for an address.
        Aggregates data from supported protocol APIs including pending rewards.
        Uses parallel fetching with per-protocol timeouts to avoid 504s.
        If previous_result is provided, timed-out protocols are filled from it.

        payment_creds / account_addresses: optional stake-account-wide
        identity sets (see resolve_wallet_context). When omitted, matching
        uses only the address's own credential — the pre-P2 behavior.
        Iagon and Surf remain address-scoped: their detection scans the
        queried address's own history/API and widening would multiply the
        Blockfrost scan cost past the timeout budget (P3).
        """
        import asyncio
        from services.http_client import blockfrost_stats

        bf_before = blockfrost_stats()

        staking = {
            'address': address,
            'protocols': {},
            'total_positions': 0,
            'total_pending_rewards': {},
            'account_scan': {
                'payment_creds': len(payment_creds) if payment_creds else 1,
                'addresses': len(account_addresses) if account_addresses else 1,
            },
        }

        # Track which protocols timed out vs returned no data
        timed_out = set()

        # Per-protocol timeout wrapper (15s per protocol, 45s overall)
        async def with_timeout(coro, name, timeout=15):
            try:
                return await asyncio.wait_for(coro, timeout=timeout)
            except asyncio.TimeoutError:
                logger.warning(f"[Staking] {name} timed out after {timeout}s for {address[:20]}...")
                timed_out.add(name)
                return None

        # Phase 1: Fetch all protocol staking positions in parallel (15s each)
        indigo, strike, liqwid, iagon, surf, indigo_cdps, indigo_sp, strike_v2 = await asyncio.gather(
            with_timeout(self.get_indigo_staking(address, payment_creds=payment_creds), "Indigo"),
            with_timeout(self.get_strike_staking(address, payment_creds=payment_creds), "Strike", timeout=20),
            with_timeout(self.get_liqwid_staking(address, payment_creds=payment_creds), "Liqwid", timeout=25),
            with_timeout(self.get_iagon_staking(address), "Iagon", timeout=60),
            with_timeout(self.get_surf_lending_positions(address), "Surf"),
            with_timeout(self.get_indigo_cdps(address, payment_creds=payment_creds), "Indigo CDPs"),
            with_timeout(self.get_indigo_stability_pool(address), "Indigo SP"),
            with_timeout(self.get_strike_v2_positions(address, account_addresses=account_addresses), "Strike V2", timeout=15),
            return_exceptions=True
        )

        # Confirmed-empty results (the protocol POSITIVELY answered "no
        # positions", as opposed to a failed/timed-out fetch → None):
        # normalize to None for assembly, but remember them — a confirmed
        # empty must neither be backfilled from stale data nor refused by
        # the downgrade guard, or a genuine protocol exit can never display.
        def _split_confirmed(val):
            if isinstance(val, dict) and val.get('confirmed_empty'):
                return None, True
            return val, False

        indigo, ce_indigo = _split_confirmed(indigo)
        indigo_cdps, ce_indigo_cdps = _split_confirmed(indigo_cdps)
        liqwid, ce_liqwid = _split_confirmed(liqwid)
        strike, ce_strike = _split_confirmed(strike)
        strike_v2, ce_strike_v2 = _split_confirmed(strike_v2)

        confirmed_empty = set()
        # Indigo SP is disabled and can never contribute data, so staking +
        # CDPs confirm the whole Indigo entry
        if ce_indigo and ce_indigo_cdps:
            confirmed_empty.add('Indigo')
        if ce_liqwid:
            confirmed_empty.add('Liqwid')
        if ce_strike and ce_strike_v2:
            confirmed_empty.add('Strike')
        staking['confirmed_empty'] = sorted(confirmed_empty)

        # Treat exceptions as None
        if isinstance(indigo, Exception):
            logger.error(f"Indigo staking error for {address[:20]}: {indigo}")
            indigo = None
        if isinstance(strike, Exception):
            logger.error(f"Strike staking error for {address[:20]}: {strike}")
            strike = None
        if isinstance(liqwid, Exception):
            logger.error(f"Liqwid staking error for {address[:20]}: {liqwid}")
            liqwid = None
        if isinstance(iagon, Exception):
            logger.error(f"Iagon staking error for {address[:20]}: {iagon}")
            timed_out.add('Iagon')
            iagon = None
        if isinstance(surf, Exception):
            logger.error(f"Surf staking error for {address[:20]}: {surf}")
            surf = None
        if isinstance(indigo_cdps, Exception):
            logger.error(f"Indigo CDPs error for {address[:20]}: {indigo_cdps}")
            indigo_cdps = None
        if isinstance(indigo_sp, Exception):
            logger.error(f"Indigo SP error for {address[:20]}: {indigo_sp}")
            indigo_sp = None
        if isinstance(strike_v2, Exception):
            logger.error(f"Strike V2 error for {address[:20]}: {strike_v2}")
            strike_v2 = None

        # Fill timed-out protocols from previous cache result — but never a
        # confirmed-empty one: the protocol answered "no positions", so
        # resurrecting stale data would mask a genuine exit
        if previous_result and previous_result.get('protocols'):
            prev = previous_result['protocols']
            protocol_map = {'Indigo': indigo, 'Strike': strike, 'Liqwid': liqwid, 'Iagon': iagon, 'Surf Lending': surf}
            for name, val in protocol_map.items():
                if name in confirmed_empty:
                    continue
                if val is None and name in prev:
                    logger.info(f"[Staking] {name} timed out — using previous cached data (stale)")
                    prev[name]['stale'] = True
                    staking['protocols'][name] = prev[name]
                    staking['total_positions'] += prev[name].get('total_positions', 0)

        # Phase 2: Fetch rewards and logos in parallel for protocols that returned data
        reward_tasks = {}
        logo_tasks = {}
        if indigo:
            reward_tasks['indigo'] = self.get_indigo_pending_rewards(address, payment_creds=payment_creds)
            logo_tasks['INDY'] = self._get_token_logo_url('INDY')
        if strike:
            reward_tasks['strike'] = self.get_strike_pending_rewards(address, staking_data=strike, payment_creds=payment_creds)
            logo_tasks['STRIKE'] = self._get_token_logo_url('STRIKE')
        if liqwid:
            reward_tasks['liqwid'] = self.get_liqwid_pending_rewards(address, staking_data=liqwid)
            logo_tasks['LQ'] = self._get_token_logo_url('LQ')
        if iagon:
            logo_tasks['IAG'] = self._get_token_logo_url('IAG')
        if surf:
            logo_tasks['ADA'] = self._get_token_logo_url('ADA')

        # Execute all rewards and logos in one parallel batch (10s timeout)
        all_keys = list(reward_tasks.keys()) + list(logo_tasks.keys())
        all_coros = [with_timeout(c, k, timeout=10) for k, c in zip(all_keys, list(reward_tasks.values()) + list(logo_tasks.values()))]
        all_results = await asyncio.gather(*all_coros, return_exceptions=True) if all_coros else []

        # Unpack results
        rewards = {}
        logos = {}
        for i, key in enumerate(all_keys):
            val = all_results[i]
            if isinstance(val, Exception):
                logger.error(f"Error fetching {key}: {val}")
                val = None
            if key in reward_tasks:
                rewards[key] = val
            else:
                logos[key] = val

        # Assemble Indigo (staking + CDPs + Stability Pool)
        if indigo or indigo_cdps or indigo_sp:
            indigo_rewards = rewards.get('indigo')

            # Initialize Indigo protocol entry
            if 'Indigo' not in staking['protocols']:
                staking['protocols']['Indigo'] = {
                    'staked': [],
                    'cdps': [],
                    'stability_pool': [],
                    'pending_indy': 0,
                    'pending_ada': 0,
                    'reward_tokens': ['INDY', 'ADA'],
                    'rewards_url': 'https://app.indigoprotocol.io/earn',
                    'total_positions': 0
                }

            indigo_proto = staking['protocols']['Indigo']

            # Staking positions
            if indigo:
                indigo_proto['staked'] = [{
                    'token': 'INDY',
                    'amount': indigo['total_staked_indy'],
                    'amount_formatted': f"{indigo['total_staked_indy']:,.6f}",
                    'positions': indigo['position_count'],
                    'logo_url': logos.get('INDY')
                }]
                indigo_proto['total_positions'] += indigo['position_count']
                staking['total_positions'] += indigo['position_count']

                if indigo_rewards:
                    indigo_proto['pending_indy'] = indigo_rewards.get('pending_indy', 0)
                    indigo_proto['pending_ada'] = indigo_rewards.get('pending_ada', 0)
                    if indigo_rewards.get('pending_indy', 0) > 0:
                        staking['total_pending_rewards']['INDY'] = staking['total_pending_rewards'].get('INDY', 0) + indigo_rewards['pending_indy']
                    if indigo_rewards.get('pending_ada', 0) > 0:
                        staking['total_pending_rewards']['ADA'] = staking['total_pending_rewards'].get('ADA', 0) + indigo_rewards['pending_ada']

            # CDP positions
            if indigo_cdps:
                indigo_proto['cdps'] = indigo_cdps.get('cdps', [])
                indigo_proto['total_collateral_ada'] = indigo_cdps.get('total_collateral_ada', 0)
                indigo_proto['cdp_count'] = indigo_cdps.get('cdp_count', 0)
                indigo_proto['total_positions'] += indigo_cdps['cdp_count']
                staking['total_positions'] += indigo_cdps['cdp_count']

            # Stability Pool positions
            if indigo_sp:
                indigo_proto['stability_pool'] = indigo_sp.get('stability_pool', [])
                indigo_proto['sp_count'] = indigo_sp.get('pool_count', 0)
                indigo_proto['total_positions'] += indigo_sp['pool_count']
                staking['total_positions'] += indigo_sp['pool_count']

        # Assemble Strike (staking + V2 account + vault deposits)
        if strike or strike_v2:
            strike_rewards = rewards.get('strike')

            strike_entry = {
                'staked': [],
                'pending_rewards': 0,
                'accumulated_rewards': 0,
                'reward_token': 'STRIKE',
                'rewards_url': 'https://app.strikefinance.org/perpetuals/ada',
                'total_positions': 0,
                'v2_balance': 0.0,
                'v2_vault_positions': [],
                'total_vault_ada': 0.0,
            }

            if strike:
                strike_entry['staked'] = [{
                    'token': 'STRIKE',
                    'amount': strike['total_staked_strike'],
                    'amount_formatted': f"{strike['total_staked_strike']:,.6f}",
                    'positions': strike['position_count'],
                    'logo_url': logos.get('STRIKE')
                }]
                strike_entry['pending_rewards'] = strike_rewards.get('pending_rewards', 0) if strike_rewards else 0
                strike_entry['accumulated_rewards'] = strike_rewards.get('accumulated_rewards', 0) if strike_rewards else 0
                strike_entry['total_positions'] += strike['position_count']
                staking['total_positions'] += strike['position_count']
                if strike_rewards and strike_rewards.get('pending_rewards', 0) > 0:
                    staking['total_pending_rewards']['STRIKE'] = (
                        staking['total_pending_rewards'].get('STRIKE', 0) + strike_rewards['pending_rewards']
                    )

            if strike_v2:
                strike_entry['v2_balance'] = strike_v2['v2_balance']
                strike_entry['v2_vault_positions'] = strike_v2['vault_positions']
                strike_entry['total_vault_ada'] = strike_v2['total_vault_ada']
                # Count V2 as one position if there's a balance, plus each vault
                v2_positions = (1 if strike_v2['v2_balance'] > 0 else 0) + len(strike_v2['vault_positions'])
                strike_entry['total_positions'] += v2_positions
                staking['total_positions'] += v2_positions

            staking['protocols']['Strike'] = strike_entry

        # Assemble Liqwid
        if liqwid:
            liqwid_rewards = rewards.get('liqwid')
            staking['protocols']['Liqwid'] = {
                'staked': [{
                    'token': 'LQ',
                    'amount': liqwid['total_staked_lq'],
                    'amount_formatted': f"{liqwid['total_staked_lq']:,.6f}",
                    'positions': liqwid['position_count'],
                    'logo_url': logos.get('LQ')
                }],
                'pending_rewards': liqwid_rewards.get('pending_rewards', 0) if liqwid_rewards else 0,
                'reward_token': 'LQ',
                'claimed_rewards': liqwid_rewards.get('claimed_rewards', 0) if liqwid_rewards else 0,
                'total_earned': liqwid_rewards.get('total_earned', 0) if liqwid_rewards else 0,
                'rewards_url': 'https://liqwid-rewards.sundaeswap.finance/',
                'total_positions': liqwid['position_count']
            }
            staking['total_positions'] += liqwid['position_count']
            if liqwid_rewards and liqwid_rewards.get('pending_rewards', 0) > 0:
                staking['total_pending_rewards']['LQ'] = staking['total_pending_rewards'].get('LQ', 0) + liqwid_rewards['pending_rewards']

        # Assemble Iagon
        if iagon:
            staking['protocols']['Iagon'] = {
                'staked': [{
                    'token': 'IAG',
                    'amount': iagon['total_staked_iag'],
                    'amount_formatted': f"{iagon['total_staked_iag']:,.6f}",
                    'positions': iagon['position_count'],
                    'logo_url': logos.get('IAG')
                }],
                'total_deposited': iagon['total_deposited'],
                'total_withdrawn': iagon['total_withdrawn'],
                'reward_token': 'IAG',
                'rewards_url': 'https://iagon.com/staking',
                'total_positions': iagon['position_count'],
                'category': 'depin',
                'note': 'Old staking contract - position calculated from transaction history'
            }
            staking['total_positions'] += iagon['position_count']

        # Always include Iagon in response so the DePIN card is always visible
        if 'Iagon' not in staking['protocols']:
            if 'Iagon' in timed_out:
                staking['protocols']['Iagon'] = {
                    'staked': [],
                    'category': 'depin',
                    'status': 'timeout',
                    'reward_token': 'IAG',
                    'rewards_url': 'https://iagon.com/staking',
                    'blockchain': 'cardano',
                    'total_positions': 0,
                }
            else:
                # Scan completed but found no staked IAG — still show the card
                staking['protocols']['Iagon'] = {
                    'staked': [],
                    'category': 'depin',
                    'status': 'no_staking',
                    'reward_token': 'IAG',
                    'rewards_url': 'https://iagon.com/staking',
                    'blockchain': 'cardano',
                    'total_positions': 0,
                }

        # Assemble Surf Lending
        if surf:
            staking['protocols']['Surf Lending'] = {
                'staked': [{
                    'token': 'ADA',
                    'amount': surf.get('total_supplied_ada', 0),
                    'amount_formatted': f"{surf.get('total_supplied_ada', 0):,.6f}",
                    'positions': surf.get('position_count', 0),
                    'logo_url': logos.get('ADA')
                }],
                'pending_rewards': surf.get('pending_rewards', 0),
                'reward_token': 'SURF',
                'apy': surf.get('apy'),
                'total_positions': surf.get('position_count', 0)
            }
            staking['total_positions'] += surf.get('position_count', 0)

        # Per-scan Blockfrost usage summary (global counters, so numbers are
        # approximate when scans overlap — still enough to spot 429 pressure)
        bf_after = blockfrost_stats()
        logger.info(
            f"[StakingScan {address[:20]}...] protocols="
            f"{sorted(staking['protocols'].keys())} "
            f"confirmed_empty={staking['confirmed_empty']} "
            f"blockfrost_requests={bf_after['requests'] - bf_before['requests']} "
            f"blockfrost_429s={bf_after['throttled_429'] - bf_before['throttled_429']}"
        )

        return staking


# ===== Chainlink Staking (Ethereum) =====

# Chainlink Staking v0.2 contracts on Ethereum mainnet
CHAINLINK_COMMUNITY_STAKING = "0xBc10f2E862ED4502144c7d632a3459F49DFCDB5e"
CHAINLINK_NODE_OP_STAKING = "0xa1D76a7cA72128541E9FCAcafbDa3a92ef94FCD5"

# Minimal ABI for reading staked balance - getStake(address) returns (uint256)
CHAINLINK_STAKING_GET_STAKE_SIG = "0x7a766460"  # getStake(address)
CHAINLINK_STAKING_GET_REWARD_SIG = "0xc00007b0"  # getReward(address)


async def get_chainlink_staking(eth_address: str) -> Optional[Dict]:
    """
    Get Chainlink staking positions for an Ethereum address.
    Reads Chainlink Staking v0.2 community pool contract via Alchemy/public RPC.

    Returns staked LINK amount and pending rewards.
    """
    from config import ALCHEMY_API_KEY, ALCHEMY_ETH_URL

    if not ALCHEMY_API_KEY:
        return None

    try:
        client = get_client("alchemy_eth", timeout=30.0)
        rpc_url = f"{ALCHEMY_ETH_URL}/v2/{ALCHEMY_API_KEY}"

        # Pad address to 32 bytes for eth_call data parameter
        addr_padded = eth_address.lower().replace('0x', '').zfill(64)

        # Try community staking pool first, then node operator pool
        total_staked = 0
        total_rewards = 0
        pool_found = None

        for pool_name, pool_address in [
            ("Community", CHAINLINK_COMMUNITY_STAKING),
            ("Node Operator", CHAINLINK_NODE_OP_STAKING)
        ]:
            # Read staked amount: getStake(address)
            stake_data = CHAINLINK_STAKING_GET_STAKE_SIG + addr_padded
            payload = {
                "jsonrpc": "2.0", "id": 1, "method": "eth_call",
                "params": [{"to": pool_address, "data": stake_data}, "latest"]
            }
            resp = await client.post(rpc_url, json=payload)
            if resp.status_code == 200:
                result = resp.json().get("result", "0x0")
                staked_raw = int(result, 16) if result != "0x" else 0
                staked_link = staked_raw / 10**18
                if staked_link > 0:
                    total_staked += staked_link
                    pool_found = pool_name

                    # Read pending rewards: getReward(address)
                    reward_data = CHAINLINK_STAKING_GET_REWARD_SIG + addr_padded
                    payload_r = {
                        "jsonrpc": "2.0", "id": 2, "method": "eth_call",
                        "params": [{"to": pool_address, "data": reward_data}, "latest"]
                    }
                    resp_r = await client.post(rpc_url, json=payload_r)
                    if resp_r.status_code == 200:
                        result_r = resp_r.json().get("result", "0x0")
                        reward_raw = int(result_r, 16) if result_r != "0x" else 0
                        total_rewards += reward_raw / 10**18

        if total_staked > 0:
            return {
                'protocol': 'Chainlink Staking',
                'pool': pool_found,
                'staked_link': total_staked,
                'pending_rewards_link': total_rewards,
                'token': 'LINK',
                'source': 'alchemy'
            }

        return None

    except Exception as e:
        logging.getLogger(__name__).error(f"Chainlink staking error for {eth_address[:20]}: {e}")
        return None


# Singleton instance
defi_service = DeFiService()
