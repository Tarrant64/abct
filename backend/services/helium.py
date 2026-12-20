"""
Helium Hotspot & Claimable Reward Tracking

Primary path: Helium Entities v2 (`/v2/wallet/{addr}`) + bulk HNT rewards oracle
+ on-chain Lazy Distributor `RecipientV0` PDA verification via Solana RPC
(accurate hotspot counts and exact unclaimed pending HNT without double-counting).
Fallback path: Legacy Helium per-wallet reward oracles (`hnt-rewards` / `mobile-rewards`).
"""

import asyncio
import base64
import hashlib
import logging
from typing import Dict, List, Optional, Tuple

from services.http_client import get_client

logger = logging.getLogger(__name__)

ORACLE_URLS = {
    'HNT': 'https://hnt-rewards.oracle.helium.io',
    'MOBILE': 'https://mobile-rewards.oracle.helium.io',
}

TOKEN_DECIMALS = {
    'HNT': 8,
    'MOBILE': 6,
}

HELIUM_WALLET_API_BASE = "https://entities.nft.helium.io/v2/wallet"
HNT_ORACLE_BULK_REWARDS_URL = "https://hnt-rewards.oracle.helium.io/bulk-rewards"
HELIUM_LAZY_DISTRIBUTOR_PROGRAM = "1azyuavdMyvsivtNxPoz6SucD18eDHeXzFCUPq5XU7w"
HNT_LAZY_DISTRIBUTOR_PDA = "6gcZXjHgKUBMedc2V1aZLFPwh8M1rPVRw7kpo2KqNrFq"
SOLANA_PUBLIC_RPCS = (
    "https://api.mainnet-beta.solana.com",
    "https://solana-rpc.publicnode.com",
)

_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B58_MAP = {c: i for i, c in enumerate(_B58_ALPHABET)}
_ED25519_P = (1 << 255) - 19
_ED25519_D = 37095705934669439343138083508754565189542113879843219016388785533085940283555
_ED25519_SQRT_M1 = 19681161376707505956807079304988542015446066515923890162744021073123829784752
_PDA_MARKER = b"ProgramDerivedAddress"
_REC_SEED = b"recipient"


def base58_decode(value: str) -> bytes:
    """Decode a Base58 string to raw bytes."""
    if not value:
        return b""
    out = bytearray()
    for idx, ch in enumerate(value):
        digit = _B58_MAP.get(ch)
        if digit is None:
            raise ValueError(f"Invalid Base58 character at index {idx}")
        carry = digit
        for j in range(len(out)):
            carry += out[j] * 58
            out[j] = carry & 0xFF
            carry >>= 8
        while carry > 0:
            out.append(carry & 0xFF)
            carry >>= 8
    leading_zeros = 0
    for ch in value:
        if ch == "1":
            leading_zeros += 1
        else:
            break
    return bytes([0] * leading_zeros) + bytes(reversed(out))


def base58_encode(data: bytes) -> str:
    """Encode raw bytes to a Base58 string."""
    if not data:
        return ""
    num = int.from_bytes(data, "big")
    chars: List[str] = []
    while num > 0:
        num, rem = divmod(num, 58)
        chars.append(_B58_ALPHABET[rem])
    leading_zeros = 0
    for b in data:
        if b == 0:
            leading_zeros += 1
        else:
            break
    return ("1" * leading_zeros) + "".join(reversed(chars))


def is_on_ed25519_curve(bytes32: bytes) -> bool:
    """Check whether a 32-byte compressed Y coordinate lies on Ed25519."""
    if len(bytes32) != 32:
        return False
    arr = bytearray(bytes32)
    sign_bit = (arr[31] >> 7) & 1
    arr[31] &= 0x7F
    y = int.from_bytes(arr, "little")
    if y >= _ED25519_P:
        return False
    y2 = (y * y) % _ED25519_P
    u = (y2 - 1 + _ED25519_P) % _ED25519_P
    v = (_ED25519_D * y2 + 1) % _ED25519_P
    v3 = (v * v % _ED25519_P) * v % _ED25519_P
    v7 = (v3 * v3 % _ED25519_P) * v % _ED25519_P
    uv7 = (u * v7) % _ED25519_P
    x = ((u * v3) % _ED25519_P) * pow(uv7, (_ED25519_P - 5) >> 3, _ED25519_P) % _ED25519_P
    vx2 = (v * ((x * x) % _ED25519_P)) % _ED25519_P
    if vx2 == u:
        return not (x == 0 and sign_bit == 1)
    if vx2 == (_ED25519_P - u) % _ED25519_P:
        x = (x * _ED25519_SQRT_M1) % _ED25519_P
        return not (x == 0 and sign_bit == 1)
    return False


def find_solana_program_address(seeds: List[bytes], program_id: bytes) -> Tuple[str, int]:
    """Derive a deterministic Solana PDA (off Ed25519 curve)."""
    joined_seeds = b"".join(seeds)
    for bump in range(255, -1, -1):
        digest = hashlib.sha256(joined_seeds + bytes([bump]) + program_id + _PDA_MARKER).digest()
        if not is_on_ed25519_curve(digest):
            return base58_encode(digest), bump
    raise ValueError("Unable to find viable Solana PDA bump")


def decode_helium_recipient_base64(
    b64_data: str,
    expected_distributor: Optional[str] = None,
    expected_asset_id: Optional[str] = None,
) -> int:
    """Decode Helium Lazy Distributor RecipientV0 account bytes to raw claimed HNT units (u64 LE).

    Layout: 8-byte discriminator + 32-byte lazy_distributor + 32-byte asset + 8-byte total_rewards (u64 LE).
    """
    if not b64_data or not isinstance(b64_data, str):
        return 0
    try:
        raw = base64.b64decode(b64_data)
    except Exception:
        return 0
    if len(raw) < 80:
        return 0
    if expected_distributor and base58_encode(raw[8:40]) != expected_distributor:
        return 0
    if expected_asset_id and base58_encode(raw[40:72]) != expected_asset_id:
        return 0
    return int.from_bytes(raw[72:80], "little")


async def _fetch_recipient_accounts(pdas: List[str]) -> Optional[List[Optional[dict]]]:
    """Fetch Solana account data via chunked getMultipleAccounts with RPC failover."""
    if not pdas:
        return []
    client = get_client("helium_oracle", timeout=15.0)
    all_values: List[Optional[dict]] = []
    for i in range(0, len(pdas), 100):
        chunk = pdas[i:i + 100]
        chunk_values = None
        for rpc in SOLANA_PUBLIC_RPCS:
            try:
                resp = await client.post(
                    rpc,
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "getMultipleAccounts",
                        "params": [chunk, {"encoding": "base64"}],
                    },
                    timeout=8.0,
                )
                if resp.status_code == 200:
                    payload = resp.json()
                    values = (payload.get("result") or {}).get("value")
                    if isinstance(values, list) and len(values) == len(chunk):
                        chunk_values = values
                        break
            except Exception as e:
                logger.debug(f"Helium RPC getMultipleAccounts failed on {rpc}: {e}")
        if chunk_values is None:
            return None
        all_values.extend(chunk_values)
    return all_values


async def _fetch_entities_v2_staking(wallet_address: str) -> Optional[Dict]:
    """Query Helium Entities v2 + bulk oracle + on-chain RecipientV0 PDAs."""
    client = get_client("helium_oracle", timeout=15.0)
    try:
        resp = await client.get(f"{HELIUM_WALLET_API_BASE}/{wallet_address}", timeout=10.0)
        if resp.status_code != 200:
            return None
        data = resp.json()
        if not isinstance(data, dict):
            return None
    except Exception as e:
        logger.debug(f"Helium Entities v2 unavailable for {wallet_address[:16]}...: {e}")
        return None

    raw_hotspots = data.get("hotspots") or []
    if not raw_hotspots:
        return None

    entity_keys: List[str] = []
    asset_ids: List[Optional[str]] = []
    pda_by_idx: List[Optional[str]] = []
    lazy_prog_bytes = base58_decode(HELIUM_LAZY_DISTRIBUTOR_PROGRAM)
    hnt_ld_bytes = base58_decode(HNT_LAZY_DISTRIBUTOR_PDA)

    for h in raw_hotspots:
        ek = h.get("entity_key_str")
        if ek:
            entity_keys.append(str(ek))
        aid = h.get("asset_id")
        asset_ids.append(str(aid) if aid else None)
        pda = None
        if aid:
            try:
                pda, _ = find_solana_program_address(
                    [_REC_SEED, hnt_ld_bytes, base58_decode(str(aid))],
                    lazy_prog_bytes,
                )
            except ValueError:
                pda = None
        pda_by_idx.append(pda)

    bulk_resp = None
    if entity_keys:
        try:
            r = await client.post(
                HNT_ORACLE_BULK_REWARDS_URL,
                json={"entityKeys": entity_keys},
                timeout=10.0,
            )
            if r.status_code == 200:
                bulk_resp = r.json()
        except Exception as e:
            logger.debug(f"Helium bulk rewards oracle error: {e}")

    valid_pdas = [p for p in pda_by_idx if p]
    rec_values = await _fetch_recipient_accounts(valid_pdas) if valid_pdas else []
    claims_verified = rec_values is not None and len(rec_values) == len(valid_pdas)

    claimed_by_asset: Dict[str, int] = {}
    if claims_verified and rec_values:
        acc_idx = 0
        for idx, pda in enumerate(pda_by_idx):
            if not pda:
                continue
            acc = rec_values[acc_idx]
            acc_idx += 1
            aid = asset_ids[idx]
            if not aid or not acc:
                continue
            acc_data = acc.get("data")
            if isinstance(acc_data, list) and acc_data:
                claimed_by_asset[aid] = decode_helium_recipient_base64(
                    acc_data[0], HNT_LAZY_DISTRIBUTOR_PDA, aid
                )

    current_rewards = (bulk_resp or {}).get("currentRewards") or {}
    total_pending_raw = 0
    for idx, h in enumerate(raw_hotspots):
        ek = h.get("entity_key_str")
        aid = asset_ids[idx]
        if not ek or ek not in current_rewards:
            continue
        try:
            life_raw = int(str(current_rewards[ek]))
            if claims_verified and aid:
                claimed_raw = claimed_by_asset.get(aid, 0)
                if life_raw > claimed_raw:
                    total_pending_raw += life_raw - claimed_raw
        except (TypeError, ValueError):
            continue

    pending_hnt = total_pending_raw / (10 ** TOKEN_DECIMALS["HNT"])
    hotspot_count = len(raw_hotspots)

    return {
        "protocols": {
            "Helium": {
                "staked": [
                    {
                        "token": "HNT",
                        "amount": pending_hnt,
                        "positions": hotspot_count,
                        "logo_url": None,
                    }
                ],
                "pending_rewards": pending_hnt,
                "reward_token": "HNT",
                "rewards_url": f"https://world.helium.com/en/wallet/{wallet_address}/performance",
                "blockchain": "solana",
                "category": "depin",
                "total_positions": hotspot_count,
                "claims_verified": claims_verified,
            }
        }
    }


async def _query_oracle(token: str, wallet_address: str) -> Optional[Dict]:
    """Query a single Helium reward oracle for pending rewards."""
    base_url = ORACLE_URLS.get(token)
    if not base_url:
        return None

    client = get_client("helium_oracle", timeout=15.0)
    try:
        resp = await client.get(
            f"{base_url}/rewards",
            params={"owner": wallet_address}
        )
        if resp.status_code == 200:
            data = resp.json()
            decimals = TOKEN_DECIMALS[token]
            lifetime_raw = int(data.get('lifetime', '0'))
            pending_raw = int(data.get('pending', '0'))
            return {
                'lifetime': lifetime_raw / (10 ** decimals),
                'pending': pending_raw / (10 ** decimals),
            }
        elif resp.status_code == 404:
            logger.debug(f"Helium {token} oracle: no rewards for {wallet_address[:20]}...")
            return None
        else:
            logger.warning(f"Helium {token} oracle returned {resp.status_code} for {wallet_address[:20]}...")
            return None
    except Exception as e:
        logger.error(f"Helium {token} oracle error for {wallet_address[:20]}...: {e}")
        return None


async def get_pending_rewards(wallet_address: str) -> Dict[str, Dict]:
    """
    Query HNT and MOBILE oracles in parallel for pending rewards.

    Returns: { 'HNT': {'lifetime': float, 'pending': float}, 'MOBILE': {...} }
    Only includes tokens with data.
    """
    results = await asyncio.gather(
        _query_oracle('HNT', wallet_address),
        _query_oracle('MOBILE', wallet_address),
        return_exceptions=True
    )

    rewards = {}
    for token, result in zip(['HNT', 'MOBILE'], results):
        if isinstance(result, Exception):
            logger.error(f"Helium {token} oracle exception: {result}")
            continue
        if result:
            rewards[token] = result

    return rewards


async def get_helium_staking(wallet_address: str) -> Optional[Dict]:
    """
    Get Helium hotspot & claimable reward position for a Solana wallet.

    Tries Helium Entities v2 + on-chain Lazy Distributor RecipientV0 PDAs first
    for accurate hotspot counts and unclaimed HNT; falls back to legacy reward
    oracles when Entities v2 is unavailable.
    """
    entities_result = await _fetch_entities_v2_staking(wallet_address)
    if entities_result:
        return entities_result

    rewards = await get_pending_rewards(wallet_address)

    if not rewards:
        return None

    # Build staked positions list from rewards data
    staked = []
    total_pending_hnt = 0

    # HNT rewards (primary after HIP-138)
    hnt_data = rewards.get('HNT')
    if hnt_data and (hnt_data['pending'] > 0 or hnt_data['lifetime'] > 0):
        total_pending_hnt = hnt_data['pending']
        staked.append({
            'token': 'HNT',
            'amount': hnt_data['lifetime'],
            'positions': 0,  # Unknown hotspot count from legacy oracle fallback
            'logo_url': None,
        })

    # MOBILE rewards (legacy, may still have balances)
    mobile_data = rewards.get('MOBILE')
    if mobile_data and (mobile_data['pending'] > 0 or mobile_data['lifetime'] > 0):
        staked.append({
            'token': 'MOBILE',
            'amount': mobile_data['lifetime'],
            'positions': 0,
            'logo_url': None,
        })

    if not staked:
        return None

    return {
        'protocols': {
            'Helium': {
                'staked': staked,
                'pending_rewards': total_pending_hnt,
                'reward_token': 'HNT',
                'rewards_url': f'https://world.helium.com/en/wallet/{wallet_address}/performance',
                'blockchain': 'solana',
                'category': 'depin',
                'total_positions': len(staked),
            }
        }
    }
