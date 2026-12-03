"""Unit tests for the Blockfrost -> Iagon Insight Cardano backend migration."""

import importlib
import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "backend"))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)


def test_retired_blockfrost_io_env_remaps_to_iagon_insight():
    with patch.dict(
        os.environ,
        {
            "BLOCKFROST_BASE_URL": "https://cardano-mainnet.blockfrost.io/api/v0",
            "BLOCKFROST_EXTERNAL_URL": "https://cardano-mainnet.blockfrost.io/api/v0",
        },
    ), patch("dotenv.load_dotenv"):
        import config
        importlib.reload(config)
        assert config.BLOCKFROST_BASE_URL == "https://mainnet.insight.iagon.com/api/v0"
        assert config.BLOCKFROST_EXTERNAL_URL == "https://mainnet.insight.iagon.com/api/v0"


@pytest.mark.asyncio
async def test_check_token_in_wallet_reads_address_amount_without_404_assets_path(monkeypatch):
    import services.defi_protocols.cardano.utils as cdp_utils

    called_paths = []

    class FakeResp:
        status_code = 200
        def json(self):
            return {
                "address": "addr1qtest",
                "amount": [
                    {"unit": "lovelace", "quantity": "50000000"},
                    {"unit": "f5808c2c990d86da54bfc97d89cee6efa20cd8461616359478d96b4c4c50", "quantity": "12345"},
                ],
            }

    async def fake_fetch(path, **kwargs):
        called_paths.append(path)
        return FakeResp()

    async def fake_hdrs():
        return {"project_id": "iagi_test"}

    monkeypatch.setattr(cdp_utils, "blockfrost_fetch", fake_fetch)
    monkeypatch.setattr(cdp_utils, "get_blockfrost_headers", fake_hdrs)

    matched = await cdp_utils.check_token_in_wallet(
        "addr1qtest",
        "f5808c2c990d86da54bfc97d89cee6efa20cd8461616359478d96b4c",
    )
    assert called_paths == ["/addresses/addr1qtest"]
    assert len(matched) == 1
    assert matched[0]["quantity"] == 12345
    assert matched[0]["asset_name_hex"] == "4c50"


@pytest.mark.asyncio
async def test_iagon_live_usage_reads_headers_without_calling_usage_metrics():
    from services import http_client, api_usage_live

    http_client.record_iagon_headers({
        "x-credits-charged": "3",
        "x-credits-remaining": "2999500",
        "x-ratelimit-limit": "100000",
        "x-ratelimit-remaining": "99400",
    })

    iagon_url = "https://mainnet.insight.iagon.com/api/v0"
    with patch("services.api_usage_live.BLOCKFROST_BASE_URL", iagon_url), \
         patch("services.api_usage_live.BLOCKFROST_EXTERNAL_URL", iagon_url), \
         patch("services.api_usage_live.get_api_key", new_callable=AsyncMock, return_value="iagi_key"):
        res = await api_usage_live._fetch_blockfrost_usage()

    assert res is not None
    assert res["source"] == "live"
    assert res["requests_limit"] == 100000
    assert res["call_count"] == 600
    assert res["credits_remaining"] == 2999500
