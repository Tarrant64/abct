"""Regression tests for Iagon key unification, Retry-After, 403 cooldown, Strike 1-call lookup, demo bgsync isolation, and Helium v2."""

import base64
import os
import sqlite3
import sys
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

BACKEND_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "backend")
)
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)


@pytest.mark.asyncio
async def test_cardano_service_prefers_iagon_db_and_env_key(monkeypatch):
    import services.api_key_manager as km_mod
    from services.cardano import CardanoService

    async def fake_db_iagon_only(name, user_id=1):
        return "iagon-db-secret" if name == "iagon" else ""

    monkeypatch.delenv("IAGON_API_KEY", raising=False)
    monkeypatch.delenv("BLOCKFROST_API_KEY", raising=False)
    monkeypatch.setattr(km_mod, "get_api_key", fake_db_iagon_only)

    svc = CardanoService()
    assert await svc._get_blockfrost_key() == "iagon-db-secret"

    async def fake_db_empty(name, user_id=1):
        return ""

    monkeypatch.setattr(km_mod, "get_api_key", fake_db_empty)
    monkeypatch.setenv("IAGON_API_KEY", "iagon-env-secret")
    svc2 = CardanoService()
    assert await svc2._get_blockfrost_key() == "iagon-env-secret"


@pytest.mark.asyncio
async def test_cardano_cexplorer_cools_down_on_dns_error(monkeypatch):
    from services import cardano as cardano_mod

    svc = cardano_mod.CardanoService()
    calls = []

    class FakeClient:
        async def get(self, url, headers=None, timeout=30.0):
            calls.append(url)
            raise httpx.ConnectError("Name or service not known")

    monkeypatch.setattr(cardano_mod, "get_client", lambda *a, **kw: FakeClient())
    assert await svc._get_address_cexplorer("addr1qtest") is None
    assert await svc._get_address_cexplorer("addr1qtest") is None
    assert len(calls) == 1


def test_http_client_parse_retry_after_clamps():
    from services.http_client import _parse_retry_after

    def _resp(val):
        r = MagicMock(spec=httpx.Response)
        r.headers = {"retry-after": val} if val is not None else {}
        return r

    assert _parse_retry_after(_resp(None), 2.0) == 2.0
    assert _parse_retry_after(_resp("0.1"), 2.0) == 1.0
    assert _parse_retry_after(_resp("7.5"), 2.0) == 7.5
    assert _parse_retry_after(_resp("999"), 2.0) == 60.0
    assert _parse_retry_after(_resp("not-a-number"), 3.0) == 3.0


def test_http_client_iagon_auth_cooldown_resets_on_new_key():
    from services import http_client

    http_client.clear_iagon_auth_cooldown()
    old_hdrs = {"project_id": "old-key"}
    new_hdrs = {"project_id": "new-key"}

    assert http_client.record_iagon_auth_error(403, old_hdrs) is True
    assert http_client.record_iagon_auth_error(403, old_hdrs) is False
    assert http_client.is_iagon_auth_in_cooldown(old_hdrs) is True
    assert http_client.is_iagon_auth_in_cooldown(new_hdrs) is False

    http_client.clear_iagon_auth_cooldown()
    assert http_client.is_iagon_auth_in_cooldown(old_hdrs) is False


@pytest.mark.asyncio
async def test_strike_staking_uses_single_indexed_lookup_and_aborts_on_403(monkeypatch):
    from services import defi as defi_mod
    from services import http_client

    http_client.clear_iagon_auth_cooldown()
    svc = defi_mod.DeFiService()
    cred = "ab" * 28
    nft_unit = f"{defi_mod.STRIKE_STAKING_NFT_POLICY}{cred}"
    strike_unit = f"{defi_mod.STRIKE_TOKEN_POLICY}535452494b45"
    monkeypatch.setattr(svc, "_get_headers", AsyncMock(return_value={"project_id": "good-key"}))

    paths = []

    class FakeResp:
        def __init__(self, status_code, payload=None, text=""):
            self.status_code = status_code
            self._payload = payload if payload is not None else []
            self.text = text

        def json(self):
            return self._payload

    async def fake_fetch(path, **kwargs):
        paths.append(path)
        return FakeResp(
            200,
            [
                {
                    "tx_hash": "tx1",
                    "output_index": 0,
                    "amount": [
                        {"unit": nft_unit, "quantity": "1"},
                        {"unit": strike_unit, "quantity": "2500000"},
                    ],
                }
            ],
        )

    monkeypatch.setattr(defi_mod, "blockfrost_fetch", fake_fetch)
    res = await svc.get_strike_staking("addr1qtest", payment_creds=[cred])
    assert paths == [f"/addresses/{defi_mod.STRIKE_STAKING_ADDRESS}/utxos/{nft_unit}"]
    assert res["total_staked_strike"] == pytest.approx(2.5)
    assert res["position_count"] == 1

    # 403 must abort immediately without triggering 15-page scan
    paths.clear()
    http_client.clear_iagon_auth_cooldown()
    monkeypatch.setattr(svc, "_get_headers", AsyncMock(return_value={"project_id": "bad-key"}))

    async def fake_403(path, **kwargs):
        paths.append(path)
        return FakeResp(403, text="Invalid API key")

    monkeypatch.setattr(defi_mod, "blockfrost_fetch", fake_403)
    assert await svc.get_strike_staking("addr1qtest", payment_creds=[cred]) is None
    assert len(paths) == 1
    assert http_client.is_iagon_auth_in_cooldown({"project_id": "bad-key"}) is True
    # Subsequent wallet call short-circuits cleanly with zero HTTP calls
    assert await svc.analyze_wallet_defi("addr1qtest") is None
    assert len(paths) == 1
    http_client.clear_iagon_auth_cooldown()


def test_wallet_balance_scheduler_detects_demo_addresses():
    from services.wallet_balance_scheduler import is_demo_wallet_address

    assert is_demo_wallet_address("DemoSo1anaWa11etAddress123456789ABC") is True
    assert is_demo_wallet_address("bc1qxy2kgdygjrsqtzq2n0yrf2493p83kkfjhx0p3z") is True
    assert is_demo_wallet_address("addr1q9realwalletaddressnotdemo123456") is False


@pytest.mark.asyncio
async def test_bgsync_db_queries_exclude_demo_users(monkeypatch, tmp_path):
    import aiosqlite
    from contextlib import asynccontextmanager
    import database as db_mod

    db_file = str(tmp_path / "bgsync_test.db")
    async with aiosqlite.connect(db_file) as conn:
        await conn.executescript("""
            CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT, is_demo INTEGER DEFAULT 0);
            CREATE TABLE wallets (id INTEGER PRIMARY KEY, user_id INTEGER, address TEXT, blockchain TEXT);
            CREATE TABLE balances (wallet_id INTEGER, updated_at TEXT);
            INSERT INTO users (id, username, is_demo) VALUES (1, 'admin', 0), (2, 'demo', 1), (3, 'demo_alt', 0);
            UPDATE users SET username = 'demo' WHERE id = 3;
            INSERT INTO wallets (id, user_id, address, blockchain) VALUES
                (60, 1, 'addr1real', 'cardano'),
                (120, 2, 'addr1demo', 'cardano'),
                (180, 3, 'addr1demo_by_name', 'cardano');
        """)
        await conn.commit()

    @asynccontextmanager
    async def fake_connect_db():
        async with aiosqlite.connect(db_file) as conn:
            yield conn

    monkeypatch.setattr(db_mod, "connect_db", fake_connect_db)
    assert await db_mod.count_wallets_in_bucket(bucket=0, bucket_count=60) == 1
    due = await db_mod.get_wallets_due_for_bgsync(bucket=0, bucket_count=60, skip_recent_minutes=30)
    assert [w["id"] for w in due] == [60]


@pytest.mark.asyncio
async def test_helium_recipient_v0_decoding_and_entities_v2(monkeypatch):
    from services import helium

    asset_id = "So11111111111111111111111111111111111111112"
    raw = bytearray(80)
    dist_bytes = helium.base58_decode(helium.HNT_LAZY_DISTRIBUTOR_PDA)
    asset_bytes = helium.base58_decode(asset_id)
    raw[8:40] = dist_bytes
    raw[40:72] = asset_bytes
    claimed_raw = 56_570_000  # 0.5657 HNT
    raw[72:80] = claimed_raw.to_bytes(8, "little")
    b64 = base64.b64encode(bytes(raw)).decode()

    assert helium.decode_helium_recipient_base64(b64, helium.HNT_LAZY_DISTRIBUTOR_PDA, asset_id) == claimed_raw
    assert helium.decode_helium_recipient_base64(b64, "11111111111111111111111111111111", asset_id) == 0

    # Round-trip PDA derivation produces valid off-curve base58 key
    pda, bump = helium.find_solana_program_address(
        [b"recipient", dist_bytes, asset_bytes],
        helium.base58_decode(helium.HELIUM_LAZY_DISTRIBUTOR_PROGRAM),
    )
    assert 0 <= bump <= 255
    assert not helium.is_on_ed25519_curve(helium.base58_decode(pda))

    class FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    class FakeClient:
        async def get(self, url, params=None, timeout=10.0):
            return FakeResp(200, {"hotspots": [{"asset_id": asset_id, "entity_key_str": "ek1"}]})

        async def post(self, url, json=None, timeout=10.0):
            if "bulk-rewards" in url:
                return FakeResp(200, {"currentRewards": {"ek1": "100000000"}})  # 1.0 HNT lifetime
            return FakeResp(200, {"result": {"value": [{"data": [b64, "base64"]}]}})

    monkeypatch.setattr(helium, "get_client", lambda *a, **kw: FakeClient())
    res = await helium.get_helium_staking("WalletPubKey1111111111111111111111111111111")
    h = res["protocols"]["Helium"]
    assert h["total_positions"] == 1
    assert h["claims_verified"] is True
    assert h["pending_rewards"] == pytest.approx(0.4343)
    assert h["staked"][0]["positions"] == 1
    assert h["staked"][0]["amount"] == pytest.approx(0.4343)


@pytest.mark.asyncio
async def test_helium_falls_back_to_oracle_when_entities_v2_unavailable(monkeypatch):
    from services import helium

    class FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    class FakeClient:
        async def get(self, url, params=None, timeout=10.0):
            if "entities.nft.helium.io" in url:
                return FakeResp(503, {})
            if "hnt-rewards" in url:
                return FakeResp(200, {"lifetime": "200000000", "pending": "50000000"})
            return FakeResp(404, {})

    monkeypatch.setattr(helium, "get_client", lambda *a, **kw: FakeClient())
    res = await helium.get_helium_staking("WalletPubKey1111111111111111111111111111111")
    h = res["protocols"]["Helium"]
    assert h["pending_rewards"] == pytest.approx(0.5)
    assert h["staked"][0]["amount"] == pytest.approx(2.0)
